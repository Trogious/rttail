#!/usr/bin/env python3
"""End-to-end tests: the real server.py and client.py over real TLS, against a real PostgreSQL.

    python3 tests/test_e2e.py [-v] [TestClass[.test_name] ...]

Needs psycopg2, the PostgreSQL server programs (initdb, pg_ctl) and the openssl command. A private database
cluster and a set of certificates are created in a temporary directory and removed afterwards, nothing
else is touched. Settings (environment):

    RTT_TEST_PYTHON         the interpreter that runs server.py and client.py (default: this one)
    RTT_TEST_PYTHON_FLAGS   its options (default: "-W error", so that any warning fails a test)
    RTT_TEST_SERVER         the server.py to test (default: the one next to this directory)
    RTT_TEST_CLIENT         the client.py to test (likewise)
    RTT_TEST_SERVER_PYTHON, RTT_TEST_CLIENT_PYTHON, RTT_TEST_SERVER_PYTHON_FLAGS, RTT_TEST_CLIENT_PYTHON_FLAGS
                            the same per program, to test one version of a program against another one
    RTT_TEST_PG_BIN         the directory of initdb and pg_ctl, if they are not found
    RTT_TEST_KEEP           set to keep the temporary directory (its path is printed)
    RTT_TEST_CHURN_SEED, RTT_TEST_CHURN_SECONDS
                            what ChurnTest does at random (default: 1), and for how long (default: 15)
"""
import atexit
import glob
import json
import os
import random
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings

try:
    import psycopg2
except ImportError:
    psycopg2 = None

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = os.environ.get('RTT_TEST_PYTHON', sys.executable)
PYTHON_FLAGS = os.environ.get('RTT_TEST_PYTHON_FLAGS', '-W error')
SERVER_CMD = [os.environ.get('RTT_TEST_SERVER_PYTHON', PYTHON)] \
    + os.environ.get('RTT_TEST_SERVER_PYTHON_FLAGS', PYTHON_FLAGS).split() \
    + [os.environ.get('RTT_TEST_SERVER', os.path.join(REPO, 'server.py'))]
CLIENT_CMD = [os.environ.get('RTT_TEST_CLIENT_PYTHON', PYTHON)] \
    + os.environ.get('RTT_TEST_CLIENT_PYTHON_FLAGS', PYTHON_FLAGS).split() \
    + [os.environ.get('RTT_TEST_CLIENT', os.path.join(REPO, 'client.py'))]
# No daylight saving time and not a whole number of hours away from UTC: any confusion of local time and
# UTC, by the programs or by the tests, changes the result.
TIME_ZONE = 'Asia/Kolkata'
WRITE_ALLOWED_EMAILS = 'writer@example.com,writer2@example.com'
ODD_PASSWORD = "p@ss w'ord\\x"
TORRENTS = [
    'Show.Name.S01E01.720p.HDTV.x264-GRP.torrent',
    'Show.Name.S01E02-E03.1080p.WEB.h264-TEAM.torrent',
    'Show.Name.S02E10-11.720p.WEB-DL.DD5.1.H.264-ABC',
    'Some.Movie.2017.1080p.BluRay.x264-SPARKS.torrent',
    'No vendor here',
    u'Za\u017c\u00f3\u0142\u0107.g\u0119\u015bl\u0105.ja\u017a\u0144.S03E04.PL.1080p-ZOLW.torrent',
    u'\u65e5\u672c\u8a9e\u306e\u30bf\u30a4\u30c8\u30eb.S01E01.1080p-GRP',
    'It\'s a "quoted" name.S05E06.x-QQ.torrent',
] + ['Bulk.Show.S%02dE%02d.1080p.WEB.h264-BULK%d.torrent' % (i // 20 + 1, i % 20 + 1, i) for i in range(1, 301)]
OPENSSL_CNF = '''
[ req ]
distinguished_name = dn
[ dn ]
[ v3_ca ]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[ ca ]
default_ca = issuer
[ issuer ]
database = index.txt
new_certs_dir = issued
serial = serial
default_md = sha256
policy = policy
unique_subject = no
[ policy ]
commonName = supplied
emailAddress = optional
[ leaf ]
basicConstraints = CA:FALSE
[ server ]
basicConstraints = CA:FALSE
subjectAltName = DNS:localhost, IP:127.0.0.1
[ server_other ]
basicConstraints = CA:FALSE
subjectAltName = DNS:other.example
'''
# Stand-ins for the download command. The first records its working directory and its argument as it is,
# the second does what the real one is expected to do: hand the argument to a shell, as one word.
TXD_SH = '''#!/bin/sh
printf '%s\\t%s\\n' "$PWD" "$1" >> "$DL_LOG"
sleep "${DL_SLEEP:-0}"
exit "${DL_EXIT:-0}"
'''
TXD_SHELL_SH = '''#!/bin/sh
sh -c "printf '%s\\n' $1" >> "$DL_LOG" 2>> "$DL_LOG.err"
'''
ARGS_SH = '''#!/bin/sh
{ printf '%d' "$#"; for a in "$@"; do printf ' [%s]' "$a"; done; printf '\\n'; } >> "$ARGS_LOG"
'''
ARGS_PY = '''import sys
print(repr(sys.argv[1:]))
'''

FIXTURE = None
PROCESSES = []  # everything that was started, so that nothing is left running when the tests are interrupted


def find_pg_bin():
    candidates = [os.environ.get('RTT_TEST_PG_BIN')]
    for program in ['pg_config', 'initdb']:
        path = shutil.which(program)
        if path is not None and 'pg_config' == program:
            try:
                candidates.append(subprocess.check_output([path, '--bindir'], universal_newlines=True).strip())
            except (OSError, subprocess.CalledProcessError):
                pass
        elif path is not None:
            candidates.append(os.path.dirname(os.path.realpath(path)))
    for pattern in ['/opt/homebrew/opt/postgresql*/bin', '/usr/local/opt/postgresql*/bin', '/usr/lib/postgresql/*/bin',
                    '/usr/pgsql-*/bin', '/usr/local/pgsql/bin', '/Applications/Postgres.app/Contents/Versions/latest/bin']:
        candidates += sorted(glob.glob(pattern), reverse=True)
    for candidate in candidates:
        if candidate and all(os.access(os.path.join(candidate, p), os.X_OK) for p in ['initdb', 'pg_ctl']):
            return candidate
    return None


def spawn(command, **kwargs):
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, **kwargs)
    PROCESSES.append(process)
    return process


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
    finally:
        s.close()


def wait_until(condition, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def read_file(path):
    try:
        with open(path, 'rb') as f:
            return f.read().decode('utf8')
    except FileNotFoundError:
        return ''


def write_script(path, content):
    with open(path, 'w') as f:
        f.write(content)
    os.chmod(path, 0o755)


class Fixture(object):
    """The temporary directory with the certificates, the helper scripts and the database cluster."""

    def __init__(self):
        if psycopg2 is None:
            raise unittest.SkipTest('psycopg2 is not installed')
        self.pg_bin = find_pg_bin()
        if self.pg_bin is None:
            raise unittest.SkipTest('initdb and pg_ctl of PostgreSQL not found (set RTT_TEST_PG_BIN)')
        if shutil.which('openssl') is None:
            raise unittest.SkipTest('the openssl command is not installed')
        if os.geteuid() == 0:
            raise unittest.SkipTest('PostgreSQL does not run as root')
        self.tmp = tempfile.mkdtemp(prefix='rtt')
        if len(self.tmp) > 70:  # the path of the socket of PostgreSQL must stay short
            os.rmdir(self.tmp)
            self.tmp = tempfile.mkdtemp(prefix='rtt', dir='/tmp')
        self.pg_started = False
        try:
            self.certs = os.path.join(self.tmp, 'certs')
            self.make_certificates()
            self.bin = os.path.join(self.tmp, 'bin')
            os.mkdir(self.bin)
            for name, content in [('txd.sh', TXD_SH), ('txd_shell.sh', TXD_SHELL_SH), ('args.sh', ARGS_SH)]:
                write_script(os.path.join(self.bin, name), content)
            self.pg_data = os.path.join(self.tmp, 'pg')
            self.pg_socket = os.path.join(self.tmp, 's')
            self.pg_port = random.randint(20000, 60000)
            self.start_database()
        except Exception:
            self.close()
            raise

    def close(self):
        if self.pg_started:
            subprocess.call([os.path.join(self.pg_bin, 'pg_ctl'), '-D', self.pg_data, '-m', 'immediate', '-w', 'stop'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.environ.get('RTT_TEST_KEEP'):
            sys.stderr.write('kept: ' + self.tmp + '\n')
        else:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def cert(self, name):
        return os.path.join(self.certs, name + '.pem')

    def key(self, name):
        return os.path.join(self.certs, name + '.key')

    def openssl(self, *args):
        p = subprocess.Popen(['openssl'] + list(args), cwd=self.certs, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = p.communicate()[0]
        if p.returncode != 0:
            raise RuntimeError('openssl ' + ' '.join(args) + ' failed:\n' + output.decode('utf8', 'replace'))

    def make_ca(self, name):
        self.openssl('req', '-config', 'openssl.cnf', '-x509', '-extensions', 'v3_ca', '-newkey', 'rsa:2048', '-nodes',
                     '-sha256', '-days', '30', '-keyout', name + '.key', '-out', name + '.pem', '-subj', '/CN=' + name)

    def make_cert(self, name, subject, ca='ca', extensions='leaf', dates=('-days', '30')):
        self.openssl('req', '-config', 'openssl.cnf', '-new', '-newkey', 'rsa:2048', '-nodes', '-sha256',
                     '-keyout', name + '.key', '-out', name + '.csr', '-subj', subject)
        self.openssl('ca', '-config', 'openssl.cnf', '-batch', '-notext', '-in', name + '.csr', '-out', name + '.pem',
                     '-cert', ca + '.pem', '-keyfile', ca + '.key', '-extensions', extensions, *dates)

    def make_certificates(self):
        os.mkdir(self.certs)
        os.mkdir(os.path.join(self.certs, 'issued'))
        for name, content in [('openssl.cnf', OPENSSL_CNF), ('index.txt', ''), ('serial', '1000\n')]:
            with open(os.path.join(self.certs, name), 'w') as f:
                f.write(content)
        self.make_ca('ca')
        self.make_ca('other_ca')
        self.make_cert('server', '/CN=localhost', extensions='server')
        self.make_cert('server_other_name', '/CN=other.example', extensions='server_other')
        self.make_cert('server_other_ca', '/CN=localhost', ca='other_ca', extensions='server')
        self.make_cert('writer', '/CN=writer/emailAddress=writer@example.com')
        self.make_cert('writer2', '/CN=writer2/emailAddress=writer2@example.com')
        self.make_cert('reader', '/CN=reader/emailAddress=reader@example.com')
        self.make_cert('noemail', '/CN=noemail')
        self.make_cert('other_ca_writer', '/CN=writer/emailAddress=writer@example.com', ca='other_ca')
        self.make_cert('expired', '/CN=expired/emailAddress=writer@example.com',
                       dates=('-startdate', '200101000000Z', '-enddate', '201231235959Z'))

    def start_database(self):
        subprocess.check_call([os.path.join(self.pg_bin, 'initdb'), '-D', self.pg_data, '-U', 'postgres', '-A', 'trust',
                               '-E', 'UTF8', '--locale=C', '-N'], stdout=subprocess.DEVNULL)
        os.mkdir(self.pg_socket)
        with open(os.path.join(self.pg_data, 'postgresql.conf'), 'a') as f:
            f.write("\nlisten_addresses = ''\nport = %d\nunix_socket_directories = '%s'\nfsync = off\n"
                    % (self.pg_port, self.pg_socket))
        with open(os.path.join(self.pg_data, 'pg_hba.conf'), 'w') as f:
            # the programs under test have to log in with their password, like anywhere else
            f.write('local all postgres trust\nlocal all all md5\n')
        subprocess.check_call([os.path.join(self.pg_bin, 'pg_ctl'), '-D', self.pg_data, '-w', '-t', '60',
                               '-l', os.path.join(self.tmp, 'pg.log'), 'start'], stdout=subprocess.DEVNULL)
        self.pg_started = True
        self.sql('postgres', "CREATE ROLE rtt LOGIN PASSWORD 'rttpass'")
        self.sql('postgres', 'CREATE ROLE rtt_odd LOGIN PASSWORD %s', (ODD_PASSWORD,))
        # the repository has no schema: this is what the statements of server.py need, with either kind
        # of timestamp column
        for database, timestamp in [('rtt', 'timestamp'), ('rtt_tz', 'timestamptz')]:
            self.sql('postgres', 'CREATE DATABASE ' + database)
            self.sql(database, 'CREATE TABLE torrent (id serial PRIMARY KEY, torrent text NOT NULL)')
            self.sql(database, 'CREATE TABLE downloaded_queue (id serial PRIMARY KEY, torrent text NOT NULL,'
                               ' downloaded_at ' + timestamp + ' NOT NULL DEFAULT now())')
            self.sql(database, 'GRANT SELECT ON torrent TO rtt, rtt_odd')
            self.sql(database, 'GRANT SELECT, INSERT, DELETE ON downloaded_queue TO rtt, rtt_odd')
            self.sql(database, 'GRANT USAGE ON SEQUENCE downloaded_queue_id_seq TO rtt, rtt_odd')
            for torrent in TORRENTS:
                self.sql(database, 'INSERT INTO torrent (torrent) VALUES (%s)', (torrent,))

    def sql(self, database, statement, params=None):
        """Runs a statement as the superuser, with the time zone of the tests. Returns the rows, if there are any."""
        conn = psycopg2.connect(host=self.pg_socket, port=self.pg_port, user='postgres', dbname=database,
                                options='-c timezone=' + TIME_ZONE)
        try:
            conn.autocommit = True
            c = conn.cursor()
            c.execute(statement, params)
            return c.fetchall() if c.description is not None else None
        finally:
            conn.close()

    def base_env(self):
        env = dict((k, v) for k, v in os.environ.items() if not k.startswith(('RTT_', 'PG')))
        env['TZ'] = TIME_ZONE
        env['PYTHONUTF8'] = '1'  # names are not ASCII only, whatever the locale the tests are run in
        return env

    def server_env(self, port, **settings):
        env = self.base_env()
        # server.py names no host: libpq finds the cluster through these
        env.update(PGHOST=self.pg_socket, PGPORT=str(self.pg_port), PGTZ=TIME_ZONE)
        env.update(RTT_HOST='127.0.0.1', RTT_PORT=str(port), RTT_CERT_FILE=self.cert('server'),
                   RTT_CERT_KEY=self.key('server'), RTT_CA_FILE=self.cert('ca'), RTT_DB_NAME='rtt', RTT_DB_USER='rtt',
                   RTT_DB_PASS='rttpass', RTT_WRITE_ALLOWED_EMAILS=WRITE_ALLOWED_EMAILS)
        env.update(settings)
        return env


def setUpModule():
    global FIXTURE
    FIXTURE = Fixture()
    atexit.register(tearDownModule)  # also when the tests are interrupted: the database must not stay behind


def tearDownModule():
    global FIXTURE
    while len(PROCESSES) > 0:
        process = PROCESSES.pop()
        if process.poll() is None:
            process.kill()
            process.wait()
    if FIXTURE is not None:
        FIXTURE.close()
        FIXTURE = None


class Server(object):
    """A running server.py."""

    def __init__(self, port=None, **settings):
        self.port = port or free_port()
        self.log_path = os.path.join(FIXTURE.tmp, 'server-%d-%d.log' % (self.port, random.randint(0, 10 ** 9)))
        self.log_file = open(self.log_path, 'wb')
        self.process = spawn(SERVER_CMD, env=FIXTURE.server_env(self.port, **settings), cwd=FIXTURE.tmp,
                             stdout=self.log_file, stderr=self.log_file)
        try:
            if not wait_until(self.accepts, 15):
                raise RuntimeError('the server did not start:\n' + self.log())
        except Exception:
            self.stop()
            raise

    def accepts(self):
        if self.process.poll() is not None:
            raise RuntimeError('the server exited:\n' + self.log())
        try:
            socket.create_connection(('127.0.0.1', self.port), 1).close()
            return True
        except OSError:
            return False

    def log(self):
        return read_file(self.log_path)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait()
        self.log_file.close()


class Daemon(object):
    """A running client.py -d, with its own directory."""

    def __init__(self, test, name, cert='writer', cwd=None, **settings):
        self.dir = test.client_dir(name)
        self.log_path = os.path.join(self.dir, 'daemon.log')
        self.log_file = open(self.log_path, 'ab')
        self.process = spawn(CLIENT_CMD + ['-d'], env=test.client_env(name, cert, **settings), cwd=cwd or self.dir,
                             stdout=self.log_file, stderr=self.log_file)

    def log(self):
        return read_file(self.log_path)

    def downloads(self):
        """What the download command was called with, one call per element."""
        return [line.split('\t')[-1] for line in read_file(os.path.join(self.dir, 'downloads.log')).splitlines()]

    def stop(self, signum=signal.SIGTERM, timeout=20):
        if self.process.poll() is None:
            self.process.send_signal(signum)
        try:
            return self.process.wait(timeout)
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            self.log_file.close()


class Raw(object):
    """A TLS connection to the server, to talk to it without client.py."""

    def __init__(self, port, cert='writer', tls=None, ca='ca', connect_only=False):
        self.buf = b''
        self.sock = socket.create_connection(('127.0.0.1', port), 10)
        if connect_only:
            return
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(FIXTURE.cert(ca))
        if cert is not None:
            context.load_cert_chain(FIXTURE.cert(cert), FIXTURE.key(cert))
        if tls is not None:
            context.minimum_version = context.maximum_version = tls
        try:
            self.sock = context.wrap_socket(self.sock, server_hostname='localhost')
        except Exception:
            self.sock.close()
            raise

    def send(self, data):
        self.sock.sendall(data if isinstance(data, bytes) else data.encode('utf8'))

    def request(self, method, params=None, request_id=1):
        req = {'jsonrpc': '2.0', 'method': method, 'id': request_id}
        if params is not None:
            req['params'] = params
        self.send(json.dumps(req))

    def read(self, timeout=10):
        """The next message of the server. None if the server closed the connection, socket.timeout if
        nothing came."""
        self.sock.settimeout(timeout)
        while True:
            hdr_end = self.buf.find(b'\r\n\r\n')
            if hdr_end >= 0:
                header = self.buf[:hdr_end].decode('ascii')
                if not header.startswith('Content-Length: '):
                    raise AssertionError('unexpected header: ' + repr(header))
                end = hdr_end + 4 + int(header[16:])
                if len(self.buf) >= end:
                    msg = json.loads(self.buf[hdr_end + 4:end].decode('utf8'))
                    self.buf = self.buf[end:]
                    return msg
            try:
                data = self.sock.recv(65536)
            except (ConnectionResetError, ssl.SSLEOFError, ssl.SSLZeroReturnError):
                return None
            if not data:
                return None
            self.buf += data

    def call(self, method, params=None, request_id=1):
        self.request(method, params, request_id)
        return self.read()

    def silent(self, seconds):
        """Whether the server sends nothing for that long (and keeps the connection open)."""
        try:
            self.read(seconds)
        except socket.timeout:
            return True
        return False

    def reset(self):
        """Closes the connection the hard way, like a client that crashed or lost its network."""
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        self.sock.close()

    def close(self):
        self.sock.close()


class FakeServer(object):
    """A TLS server which does what a test tells it to, to see how client.py copes."""

    def __init__(self, handler, cert='server'):
        self.handler = handler
        self.errors = []
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.verify_mode = ssl.CERT_REQUIRED
        self.context.load_cert_chain(FIXTURE.cert(cert), FIXTURE.key(cert))
        self.context.load_verify_locations(FIXTURE.cert('ca'))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.run)
        self.thread.daemon = True
        self.thread.start()

    def run(self):
        while True:
            try:
                conn, address = self.sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(20)
                tls = self.context.wrap_socket(conn, server_side=True)
                try:
                    self.handler(tls)
                finally:
                    tls.close()
            except Exception as e:
                self.errors.append(e)
                conn.close()

    def close(self):
        self.sock.close()


def frame(message):
    """A message the way the server sends it."""
    body = (message if isinstance(message, str) else json.dumps(message)).encode('utf8')
    return b'Content-Length: ' + str(len(body)).encode('ascii') + b'\r\n\r\n' + body


def read_request(tls):
    """What client.py sends is a JSON object, with nothing around it."""
    data = b''
    while True:
        chunk = tls.recv(4096)
        if not chunk:
            raise AssertionError('connection closed in the middle of a request: ' + repr(data))
        data += chunk
        try:
            return json.loads(data.decode('utf8'))
        except ValueError:
            pass


class E2ETestCase(unittest.TestCase):
    maxDiff = None
    database = 'rtt'

    def setUp(self):
        self.servers = []
        for database in ['rtt', 'rtt_tz']:
            FIXTURE.sql(database, 'TRUNCATE downloaded_queue RESTART IDENTITY')
        self.clients = os.path.join(FIXTURE.tmp, 'clients-%d' % random.randint(0, 10 ** 9))
        os.mkdir(self.clients)

    def tearDown(self):
        if self.failed():
            for server in self.servers:
                sys.stderr.write('\n--- server log of ' + self.id() + ':\n' + server.log())

    def failed(self):
        outcome = getattr(self, '_outcome', None)
        if hasattr(outcome, 'errors'):  # before Python 3.11
            return any(error for test, error in outcome.errors)
        result = getattr(outcome, 'result', None)
        return any(test is self for test, text in getattr(result, 'failures', []) + getattr(result, 'errors', []))

    # the server

    def start_server(self, **settings):
        settings.setdefault('RTT_DB_NAME', self.database)
        server = Server(**settings)
        self.addCleanup(server.stop)
        self.servers.append(server)
        self.server = server
        return server

    def sql(self, statement, params=None):
        return FIXTURE.sql(self.database, statement, params)

    def queue(self, *entries):
        """Puts (torrent, downloaded_at) pairs into the queue, the timestamps being local times."""
        for torrent, downloaded_at in entries:
            self.sql('INSERT INTO downloaded_queue (torrent, downloaded_at) VALUES (%s, %s)', (torrent, downloaded_at))

    def queued(self):
        return [row[0] for row in self.sql('SELECT torrent FROM downloaded_queue ORDER BY id')]

    def run_server(self, *args, **settings):
        """Runs server.py with arguments (-q, --purge) to its end."""
        settings.setdefault('RTT_DB_NAME', self.database)
        return subprocess.run(SERVER_CMD + list(args), env=FIXTURE.server_env(free_port(), **settings), cwd=FIXTURE.tmp,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding='utf8', timeout=30)

    def log_count(self, text, server=None):
        return (server or self.server).log().count(text)

    def wait_log(self, text, count=1, server=None):
        self.assertTrue(wait_until(lambda: self.log_count(text, server) >= count),
                        'not %d times in the server log: %s\n%s' % (count, text, (server or self.server).log()))

    def assert_responsive(self, server=None, within=3):
        """The server answers a simple request without delay, whatever else is going on."""
        started = time.time()
        raw = Raw((server or self.server).port, 'reader')
        try:
            response = raw.call('list', {'limit': 1})
        finally:
            raw.close()
        self.assertEqual([t['id'] for t in response['result']['torrents']], [len(TORRENTS)])
        self.assertLess(time.time() - started, within)

    # client.py

    def client_dir(self, name):
        path = os.path.join(self.clients, name)
        if not os.path.isdir(path):
            os.makedirs(os.path.join(path, 'dl'))
        return path

    def client_env(self, name, cert='writer', port=None, **settings):
        path = self.client_dir(name)
        env = FIXTURE.base_env()
        env.update(RTT_HOST='127.0.0.1', RTT_PORT=str(port or self.server.port), RTT_CERT_FILE=FIXTURE.cert(cert),
                   RTT_CERT_KEY=FIXTURE.key(cert), RTT_CA_FILE=FIXTURE.cert('ca'), RTT_CHDIR=os.path.join(path, 'dl'),
                   RTT_LATEST_FILE=os.path.join(path, 'latest.txt'), RTT_SOCKET_TIMEOUT='20',
                   RTT_DOWNLOAD_CMD=os.path.join(FIXTURE.bin, 'txd.sh'), DL_LOG=os.path.join(path, 'downloads.log'),
                   RTT_PID_PATH=os.path.join(path, 'pid'))  # the versions before this one insist on it
        env.update(settings)
        return env

    def client(self, *args, **settings):
        """Runs client.py to its end."""
        timeout = settings.pop('timeout', 30)
        return subprocess.run(CLIENT_CMD + list(args), env=self.client_env(settings.pop('name', 'client'), **settings),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding='utf8', timeout=timeout)

    def assert_client(self, result, stdout=None, returncode=0, stderr=''):
        """The usual: it worked, said this and complained about nothing."""
        self.assertEqual((result.returncode, result.stderr), (returncode, stderr), result.stdout)
        if stdout is not None:
            self.assertEqual(result.stdout, stdout)

    def start_daemon(self, name='daemon', subscribes=True, **settings):
        subscribed = self.log_count('client subscribed') if subscribes else 0
        daemon = Daemon(self, name, **settings)
        self.addCleanup(daemon.stop, signal.SIGKILL)
        if subscribes:
            self.wait_log('client subscribed', subscribed + 1)
        return daemon

    def assert_downloads(self, daemon, expected, in_order=True):
        """What is announced together is downloaded in that order; what is announced later is downloaded
        at the same time, so there is no order between the two."""
        self.assertTrue(wait_until(lambda: len(daemon.downloads()) >= len(expected)),
                        'downloaded %r, not %r\n%s' % (daemon.downloads(), expected, daemon.log()))
        time.sleep(0.3)  # and nothing else follows
        if in_order:
            self.assertEqual(daemon.downloads(), expected)
        else:
            self.assertEqual(sorted(daemon.downloads()), sorted(expected))

    def raw(self, cert='writer', **kwargs):
        raw = Raw(self.server.port, cert, **kwargs)
        self.addCleanup(raw.close)
        return raw

    def fake_server(self, handler, **kwargs):
        fake = FakeServer(handler, **kwargs)
        self.addCleanup(fake.close)
        return fake


class ListTest(E2ETestCase):
    def test_list(self):
        self.start_server()
        expected = ['%d %s\n' % (i + 1, t) for i, t in enumerate(TORRENTS)]
        self.assert_client(self.client(), ''.join(expected[-10:]))
        self.assert_client(self.client('3'), ''.join(expected[-3:]))
        self.assert_client(self.client('0'), '')
        # the answer does not fit into one read, and includes the names which are not ASCII
        self.assert_client(self.client('1000'), ''.join(expected))

    def test_list_with_any_certificate_of_the_ca(self):
        self.start_server()
        for cert in ['reader', 'noemail']:
            self.assert_client(self.client('1', cert=cert), '%d %s\n' % (len(TORRENTS), TORRENTS[-1]))

    def test_details(self):
        self.start_server()
        response = self.raw('reader').call('list', {'limit': len(TORRENTS)}, 7)
        self.assertEqual((response['jsonrpc'], response['id']), ('2.0', 7))
        torrents = response['result']['torrents']
        self.assertEqual([(t['id'], t['torrent']) for t in torrents], list(enumerate(TORRENTS, 1)))
        self.assertEqual([(t['vendor'], t['season'], t['episodes']) for t in torrents[:5]],
                         [('GRP', '01', ['01']), ('TEAM', '01', ['02', '03']), ('ABC', '02', ['10', '11']),
                          ('SPARKS', None, None), (None, None, None)])

    def test_limit(self):
        self.start_server()
        raw = self.raw('reader')
        for limit, expected in [(3, 3), ('5', 5), (3.7, 3), (True, 1), (0, 0), (10 ** 30, len(TORRENTS)),
                                # not a count: the default
                                (-1, 10), ('abc', 10), (None, 10), ([1], 10), ({}, 10)]:
            self.assertEqual(len(raw.call('list', {'limit': limit})['result']['torrents']), expected, limit)
        self.assertEqual(len(raw.call('list', {})['result']['torrents']), 10)
        self.assertEqual(len(raw.call('list')['result']['torrents']), 10)

    def test_arguments(self):
        for args in [['abc'], ['-5'], ['1', '2'], ['-x'], ['-q', 'abc'], ['-q', '1', '2'], ['-d', 'x'], ['-n', 'x'], ['']]:
            result = self.client(*args, port=1)
            self.assertEqual((result.returncode, result.stdout), (2, ''), args)
            self.assertIn('usage: client.py', result.stderr)
        for args in [['-h'], ['--help']]:
            result = self.client(*args, port=1)
            self.assertEqual((result.returncode, result.stdout), (0, ''), args)
            self.assertIn('usage: client.py', result.stderr)


class QueueTest(E2ETestCase):
    def test_show_queue(self):
        self.start_server()
        self.assert_client(self.client('-q'), '')
        self.queue(('First.S01E01-GRP', '2026-06-15 12:34:56.7'), ('Second one', '2026-06-15 23:59:59.999'),
                   ('Third.S01E03-GRP', '2026-12-31 00:00:00'))
        # the newest first, with the local time at which it was queued
        expected = ['Third.S01E03-GRP 2026-12-31_00:00:00\n', 'Second one 2026-06-15_23:59:59\n',
                    'First.S01E01-GRP 2026-06-15_12:34:56\n']
        self.assert_client(self.client('-q'), ''.join(expected))
        self.assert_client(self.client('-q', '2'), ''.join(expected[:2]))
        self.assert_client(self.client('-q', '0'), '')
        self.assert_client(self.client('-q', cert='reader'), ''.join(expected))

    def test_show_queue_after_2038(self):
        self.start_server()
        self.queue(('Future.S01E01-GRP', '2040-02-03 04:05:06'))
        self.assert_client(self.client('-q'), 'Future.S01E01-GRP 2040-02-03_04:05:06\n')

    def test_add_to_queue(self):
        names = ['Show.Name.S01E01.720p.HDTV.x264-GRP', 'Name with  two spaces', 'It\'s "quoted" [1080p] *?$(x)`y`',
                 TORRENTS[5], TORRENTS[6]]
        for name in names:
            result = self.run_server('-q', name)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''), name)
        self.assertEqual(self.queued(), names)
        # several arguments are one name
        self.assertEqual(self.run_server('-q', 'Some', 'Movie', '2017').returncode, 0)
        self.assertEqual(self.queued()[-1], 'Some Movie 2017')
        seconds = self.sql('SELECT EXTRACT(EPOCH FROM now() - min(downloaded_at)) FROM downloaded_queue')[0][0]
        self.assertTrue(0 <= seconds < 60, seconds)

    def test_add_nothing_to_queue(self):
        for args in [['-q', ''], ['-q', ' ', ' ']]:
            result = self.run_server(*args)
            self.assertEqual((result.returncode, result.stdout), (2, ''), args)
            self.assertIn('empty name', result.stderr)
        self.assertEqual(self.queued(), [])

    def test_purge(self):
        self.queue(('A', '2026-06-15 12:00:00'), ('B', '2026-06-15 12:00:01'))
        result = self.run_server('--purge')
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        self.assertEqual(self.queued(), [])
        # the queue goes on where it was: entries queued from now on are newer than the purged ones
        self.run_server('-q', 'C')
        self.assertEqual(self.sql('SELECT id FROM downloaded_queue'), [(3,)])

    def test_purge_after_entries_of_the_same_second(self):
        """Such entries were announced with times ahead of the clock: what is queued after the purge must
        not be older than those for the clients."""
        self.start_server()
        daemon = self.start_daemon()
        self.sql("INSERT INTO downloaded_queue (torrent) SELECT 'Same.Second.' || g FROM generate_series(1, 4) g")
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['Same.Second.%d' % i for i in range(1, 5)])
        started = time.time()
        result = self.run_server('--purge')
        self.assertEqual((result.returncode, result.stdout), (0, ''))
        self.assertRegex(result.stderr, 'waiting [1-4] s')
        self.assertTrue(1.5 < time.time() - started < 8, time.time() - started)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.run_server('-q', 'After.The.Purge').returncode, 0)
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['Same.Second.%d' % i for i in range(1, 5)] + ['After.The.Purge'])
        # an entry from further ahead than that is not waited for, but pointed out
        self.sql("INSERT INTO downloaded_queue (torrent, downloaded_at) VALUES ('From.The.Future', now() + interval '1 hour')")
        started = time.time()
        result = self.run_server('--purge')
        self.assertEqual((result.returncode, result.stdout), (0, ''))
        self.assertRegex(result.stderr, 'times up to 36[0-9][0-9] s from now')
        self.assertLess(time.time() - started, 3)
        self.assertEqual(self.queued(), [])

    def test_arguments(self):
        # none of these may be taken for "run the server"
        for args in [['-q'], ['--purge', 'x'], ['-x'], ['x']]:
            result = self.run_server(*args)
            self.assertEqual((result.returncode, result.stdout), (2, ''), args)
            self.assertIn('usage: server.py', result.stderr)
        for args in [['-h'], ['--help']]:
            result = self.run_server(*args)
            self.assertEqual((result.returncode, result.stdout), (0, ''), args)
            self.assertIn('usage: server.py', result.stderr)

    def test_notify_command(self):
        log = os.path.join(self.clients, 'args.log')
        command = os.path.join(FIXTURE.bin, 'args.sh')
        for args, expected in [('', '0'), ('-n', '1 [-n]'), ('-a:b c:-d', '3 [-a] [b c] [-d]'), (None, '0')]:
            settings = {} if args is None else {'RTT_NOTIFY_ARGS': args}
            result = self.run_server('-q', 'X', RTT_NOTIFY_CMD=command, ARGS_LOG=log, **settings)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
            self.assertEqual(read_file(log).splitlines()[-1], expected)
        # without a command (the default, and as start_server.sh has it) nothing is run
        os.remove(log)
        self.assertEqual(self.run_server('-q', 'X', RTT_NOTIFY_CMD='', ARGS_LOG=log).returncode, 0)
        self.assertEqual(self.run_server('-q', 'X', ARGS_LOG=log).returncode, 0)
        self.assertFalse(os.path.exists(log))
        self.assertEqual(len(self.queued()), 6)

    def test_notify_command_fails(self):
        result = self.run_server('-q', 'X', RTT_NOTIFY_CMD=os.path.join(FIXTURE.bin, 'missing.sh'))
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertIn('queued, but the notify command failed', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        result = self.run_server('-q', 'Y', RTT_NOTIFY_CMD='false')
        self.assertEqual((result.returncode, result.stdout), (0, ''))
        self.assertIn('queued, but the notify command exited with status 1', result.stderr)
        self.assertEqual(self.queued(), ['X', 'Y'])

    def test_notify_command_notifies(self):
        """The whole chain: server.py -q queues and runs client.py -n, the subscribed client downloads."""
        self.start_server()
        daemon = self.start_daemon()
        # the notify command brings its own settings, like start_client.sh does
        notifier = os.path.join(self.clients, 'notify.sh')
        settings = sorted((k, v) for k, v in self.client_env('notifier').items() if k.startswith('RTT_'))
        write_script(notifier, '#!/bin/sh\n' + ''.join("export %s='%s'\n" % setting for setting in settings)
                     + 'exec ' + ' '.join("'" + c + "'" for c in CLIENT_CMD) + ' "$@"\n')
        result = self.run_server('-q', 'Chain.S01E01-GRP', RTT_NOTIFY_CMD=notifier, RTT_NOTIFY_ARGS='-n')
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, '', ''))
        self.assert_downloads(daemon, ['Chain.S01E01-GRP'])

    def test_database_errors(self):
        for args in [['-q', 'X'], ['--purge']]:
            result = self.run_server(*args, RTT_DB_PASS='wrong')
            self.assertEqual((result.returncode, result.stdout), (1, ''), args)
            self.assertIn('password authentication failed', result.stderr)
            self.assertNotIn('Traceback', result.stderr)

    def test_database_settings(self):
        """Name, user and password are parts of a libpq connection string, as they have always been."""
        expected = '%d %s\n' % (len(TORRENTS), TORRENTS[-1])
        # so a password with spaces or quotes is quoted the way libpq wants it
        quoted = "'" + ODD_PASSWORD.replace('\\', '\\\\').replace("'", "\\'") + "'"
        self.start_server(RTT_DB_USER='rtt_odd', RTT_DB_PASS=quoted)
        self.assert_client(self.client('1'), expected)
        self.assertEqual(self.run_server('-q', 'X', RTT_DB_USER='rtt_odd', RTT_DB_PASS=quoted).returncode, 0)
        self.assertEqual(self.queued(), ['X'])
        # and is not understood without (which the client is told, instead of getting an empty list)
        self.start_server(RTT_DB_USER='rtt_odd', RTT_DB_PASS=ODD_PASSWORD)
        self.assert_client(self.client('1'), '', 1, 'server error: Database error (-32000)\n')
        # more settings can follow one
        self.start_server(RTT_DB_NAME='no_such_database dbname=' + self.database, RTT_DB_USER='rtt connect_timeout=5')
        self.assert_client(self.client('1'), expected)
        # and the ones which are left empty are left to libpq
        self.start_server(RTT_DB_NAME='', RTT_DB_USER='', RTT_DB_PASS='', PGDATABASE=self.database, PGUSER='rtt',
                          PGPASSWORD='rttpass')
        self.assert_client(self.client('1'), expected)


class QueueWithTimeZoneColumnTest(QueueTest):
    """The same with "downloaded_at timestamptz" instead of "downloaded_at timestamp"."""
    database = 'rtt_tz'


class SubscribeTest(E2ETestCase):
    def test_notify(self):
        self.start_server()
        a = self.start_daemon('a')
        b = self.start_daemon('b', cert='writer2')
        self.queue(('First.S01E01-GRP', '2026-06-15 12:00:00'), ('Second with spaces', '2026-06-15 12:00:01'))
        self.assert_client(self.client('-n'))
        for daemon in [a, b]:
            # in the order of the queue; the name with spaces as one shell word
            self.assert_downloads(daemon, ['First.S01E01-GRP', "'Second with spaces'"])
        # nothing new: nothing to download
        self.assert_client(self.client('-n'))
        self.queue(('Third.S01E03-GRP', '2026-06-15 12:00:02'))
        self.assert_client(self.client('-n'))
        for daemon in [a, b]:
            self.assert_downloads(daemon, ['First.S01E01-GRP', "'Second with spaces'", 'Third.S01E03-GRP'])
            self.assertEqual([name for name in os.listdir(daemon.dir) if name.startswith('latest.txt.')], [])
        # what was downloaded is remembered when the client is restarted
        self.assertEqual(a.stop(), 0)
        self.start_daemon('a')
        self.queue(('Fourth.S01E04-GRP', '2026-06-15 12:00:03'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(a, ['First.S01E01-GRP', "'Second with spaces'", 'Third.S01E03-GRP', 'Fourth.S01E04-GRP'])

    def test_download_directory(self):
        self.start_server()
        daemon = self.start_daemon()
        self.queue(('First.S01E01-GRP', '2026-06-15 12:00:00'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['First.S01E01-GRP'])
        directory = read_file(os.path.join(daemon.dir, 'downloads.log')).split('\t')[0]
        self.assertEqual(os.path.realpath(directory), os.path.realpath(os.path.join(daemon.dir, 'dl')))

    def test_entries_of_the_same_second(self):
        self.start_server()
        daemon = self.start_daemon()
        self.queue(('A', '2026-06-15 12:00:00.1'), ('B', '2026-06-15 12:00:00.5'), ('C', '2026-06-15 12:00:00.9'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B', 'C'])
        # also if the next one is queued in a second which was announced already
        self.queue(('D', '2026-06-15 12:00:00.95'), ('E', '2026-06-15 12:00:01'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B', 'C', 'D', 'E'])
        self.queue(('F', '2026-06-15 12:00:30'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B', 'C', 'D', 'E', 'F'])

    def test_clock_set_back(self):
        self.start_server()
        daemon = self.start_daemon()
        self.queue(('A', '2026-06-15 12:00:00'))
        self.assert_client(self.client('-n'))
        self.queue(('B', '2026-06-15 11:00:00'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B'])

    def test_queued_while_not_subscribed(self):
        self.start_server()
        self.queue(('A', '2026-06-15 12:00:00'))
        # no notification is needed for what is in the queue already
        daemon = self.start_daemon()
        self.assert_downloads(daemon, ['A'])
        self.assertEqual(daemon.stop(), 0)
        self.queue(('B', '2026-06-15 12:00:01'))
        self.assert_client(self.client('-n'))  # nobody is listening
        daemon = self.start_daemon()
        self.assert_downloads(daemon, ['A', 'B'])

    def test_server_restart(self):
        server = self.start_server()
        daemon = self.start_daemon(RTT_SOCKET_TIMEOUT='1')
        self.queue(('A', '2026-06-15 12:00:00'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A'])
        server.stop()
        self.queue(('B', '2026-06-15 12:00:01'))
        result = self.client('-n')
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertIn('conn refused', result.stderr)
        self.start_server(port=server.port)
        # the client comes back by itself and gets what it missed
        self.assert_downloads(daemon, ['A', 'B'])
        self.wait_log('client subscribed')
        self.queue(('C', '2026-06-15 12:00:02'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B', 'C'])
        self.assertIn('waiting', daemon.log())

    def test_only_subscribers_are_notified(self):
        self.start_server()
        subscriber = self.raw('writer')
        self.assertEqual(subscriber.call('subscribe', request_id=5), {'jsonrpc': '2.0', 'id': 5, 'result': {'subscribed': True}})
        bystanders = [self.raw('writer'), self.raw('reader')]
        self.assertEqual(bystanders[0].call('list', {'limit': 0})['result'], {'torrents': []})
        self.queue(('First.S01E01.720p-GRP', '2026-06-15 12:00:00'), ('Second one', '2026-06-15 12:00:07'))
        notifier = self.raw('writer2')
        self.assertEqual(notifier.call('notify_d', request_id=9), {'jsonrpc': '2.0', 'id': 9, 'result': {'notified': 1}})
        # 2026-06-15 12:00:00 +05:30
        self.assertEqual(subscriber.read(), {'jsonrpc': '2.0', 'id': 9, 'result': {'notify_d': [
            {'entry': 'First.S01E01.720p-GRP', 'downloaded_at': 1781505000, 'vendor': 'GRP', 'season': '01', 'episodes': ['01']},
            {'entry': 'Second one', 'downloaded_at': 1781505007, 'vendor': None, 'season': None, 'episodes': None}]}})
        self.assertEqual(notifier.call('request_space_report', request_id=10),
                         {'jsonrpc': '2.0', 'id': 10, 'result': {'requested': 1}})
        self.assertEqual(subscriber.read(), {'jsonrpc': '2.0', 'id': 1, 'method': 'report_space'})
        for raw in bystanders + [notifier]:
            self.assertTrue(raw.silent(0.3))

    def test_messages_begin_where_records_begin(self):
        """client.py used to read like this: whatever one read returns is the beginning of a message, and
        nothing but that message follows until its end. So no TLS record may hold parts of two messages, also
        when they had to wait for a client which is slow to take them."""
        def read(sock):
            total = b''
            content_len = None
            while content_len is None or len(total) < content_len:
                data = sock.recv(4096)
                self.assertNotEqual(data, b'')
                total += data
                hdr_end = total.find(b'\r\n\r\n')
                if hdr_end >= 0:
                    self.assertTrue(total.startswith(b'Content-Length: '), total[:60])
                    content_len = int(total[16:hdr_end]) + hdr_end + 4
            self.assertEqual(len(total), content_len)
            return json.loads(total[hdr_end + 4:].decode('utf8'))

        self.start_server(RTT_SEND_TIMEOUT='60')
        self.sql("INSERT INTO downloaded_queue (torrent) SELECT 'Filler.Show.S01E' || g || '.1080p.WEB.h264-SOMEGROUP"
                 ".with.a.long.name.to.pad.the.answer' FROM generate_series(1, 30000) g")
        slow = self.raw('writer')
        slow.request('subscribe')
        for i in range(3):
            self.assert_client(self.client('-n'))
        slow.request('space_report', {'space': 1, 'unit': 'G'})  # not listened to before it took all of this
        time.sleep(0.5)
        self.assertEqual(self.log_count('free space'), 0)
        slow.sock.settimeout(30)
        self.assertEqual(read(slow.sock)['result'], {'subscribed': True})
        for i in range(4):
            self.assertEqual(len(read(slow.sock)['result']['notify_d']), 30000)
        self.wait_log('free space: 1G')

    def test_space_report(self):
        self.start_server()
        self.start_daemon('a')
        self.start_daemon('b', cert='writer2')
        self.assert_client(self.client('-r'))
        self.wait_log('free space: ', 2)
        lines = [line.split(': ', 1)[1] for line in self.server.log().splitlines()]
        reports = [(lines[i - 1], line) for i, line in enumerate(lines) if line.startswith('free space: ')]
        for client, space in reports:
            # the free space of the download directory, in the largest unit that leaves a whole number
            self.assertRegex(space, r'^free space: [0-9]{1,4}[BKMGTPEZY]$')
            self.assertRegex(client, r'^space report from: \([0-9]+,r 127\.0\.0\.1\)$')
        self.assertEqual(len(set(client for client, space in reports)), 2)

    def test_space_report_values(self):
        self.start_server()
        raw = self.raw('reader')
        raw.request('space_report', {'space': 12, 'unit': 'G'})
        self.wait_log('free space: 12G\n')
        for params in [{'space': 12}, {'unit': 'G'}, {'space': '12', 'unit': 'G'}, {'space': 1, 'unit': 'G\nfake line'},
                       {'space': 1, 'unit': 'G\n'}, {'space': 1, 'unit': ''},
                       {'space': True, 'unit': 'G'}, {'space': 1, 'unit': 7}, {}]:
            self.assertEqual(raw.call('space_report', params)['error']['code'], -32602, params)
        self.assertEqual(self.log_count('free space'), 1)

    def test_heartbeat(self):
        self.start_server()
        daemon = self.start_daemon(RTT_SOCKET_TIMEOUT='1')
        time.sleep(3.5)
        self.assertEqual(self.log_count('removing'), 1)  # the connection that checked whether the server is up
        self.queue(('A', '2026-06-15 12:00:00'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A'])
        self.assertEqual(self.log_count('client subscribed'), 1)

    def test_download_argument_is_one_shell_word(self):
        names = ['Plain.Name.S01E01-GRP', 'Name With Spaces', "It's Always Sunny S01E01", "It's.Always.Sunny",
                 'Say "hi" S01E02', 'Semi;colon `echo INJECTED` $(echo INJECTED) & more', 'Pipe|and>redirect<in',
                 'Glob*?[x]{a,b}~', TORRENTS[5], TORRENTS[6] + ' x', '-n leading dash', 'back\\slash', '$HOME', "'", '#']
        self.start_server()
        daemon = self.start_daemon(RTT_DOWNLOAD_CMD=os.path.join(FIXTURE.bin, 'txd_shell.sh'))
        self.queue(*[(name, '2026-06-15 12:00:%02d' % i) for i, name in enumerate(names)])
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, names)
        self.assertEqual(read_file(os.path.join(daemon.dir, 'downloads.log.err')), '')
        self.assertEqual(os.listdir(os.path.join(daemon.dir, 'dl')), [])

    def test_relative_paths(self):
        """The download directory is where the download command runs, not where the client moves to."""
        self.start_server()
        start_dir = self.client_dir('daemon')
        for name in ['writer.pem', 'writer.key', 'ca.pem']:
            shutil.copy(os.path.join(FIXTURE.certs, name), start_dir)
        shutil.copy(os.path.join(FIXTURE.bin, 'txd.sh'), os.path.join(start_dir, 'dl'))
        daemon = self.start_daemon(cwd=start_dir, RTT_CERT_FILE='./writer.pem', RTT_CERT_KEY='./writer.key',
                                   RTT_CA_FILE='./ca.pem', RTT_LATEST_FILE='./latest.txt', RTT_CHDIR='./dl',
                                   RTT_DOWNLOAD_CMD='./txd.sh', RTT_SOCKET_TIMEOUT='1')
        for i, name in enumerate(['A', 'B', 'C']):
            self.queue((name, '2026-06-15 12:00:%02d' % i))
            self.assert_client(self.client('-n'))
            self.assert_downloads(daemon, ['A', 'B', 'C'][:i + 1])
        self.assertEqual(sorted(os.listdir(os.path.join(start_dir, 'dl'))), ['txd.sh'])
        self.assertEqual(read_file(os.path.join(start_dir, 'latest.txt')), '1781505002')
        # and the certificates are still found when the client has to connect again
        self.server.stop()
        self.start_server(port=self.server.port)
        self.wait_log('client subscribed')
        self.queue(('D', '2026-06-15 12:00:03'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B', 'C', 'D'])
        self.assert_client(self.client('-r'))
        self.wait_log('free space: ')

    def test_failed_download(self):
        self.start_server()
        daemon = self.start_daemon(DL_EXIT='3')
        self.queue(('A', '2026-06-15 12:00:00'), ('B', '2026-06-15 12:00:01'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B'])
        self.assertTrue(wait_until(lambda: daemon.log().count('download command exited with status 3') == 2), daemon.log())
        missing = self.start_daemon('missing', cert='writer2', RTT_DOWNLOAD_CMD=os.path.join(FIXTURE.bin, 'missing.sh'))
        self.assertTrue(wait_until(lambda: missing.log().count('No such file or directory') == 2), missing.log())
        self.assertIsNone(missing.process.poll())

    def test_stop(self):
        self.start_server()
        for signum in [signal.SIGTERM, signal.SIGINT, signal.SIGUSR1]:
            daemon = self.start_daemon('daemon%d' % signum, RTT_SOCKET_TIMEOUT='60')
            started = time.time()
            self.assertEqual(daemon.stop(signum), 0)
            self.assertLess(time.time() - started, 3)
        # also while it waits to connect again
        daemon = self.start_daemon('nowhere', subscribes=False, port=free_port(), RTT_SOCKET_TIMEOUT='60')
        self.assertTrue(wait_until(lambda: 'waiting' in daemon.log()), daemon.log())
        started = time.time()
        self.assertEqual(daemon.stop(), 0)
        self.assertLess(time.time() - started, 3)
        # and while it is connecting, to something that accepts the connection and then says nothing
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(('127.0.0.1', 0))
        sock.listen(5)
        daemon = self.start_daemon('silence', subscribes=False, port=sock.getsockname()[1], RTT_SOCKET_TIMEOUT='60')
        time.sleep(1.5)
        started = time.time()
        self.assertEqual(daemon.stop(), 0)
        self.assertLess(time.time() - started, 3)
        self.assertEqual(daemon.log(), '')

    def test_stop_during_download(self):
        self.start_server()
        daemon = self.start_daemon(DL_SLEEP='2')
        self.queue(('A', '2026-06-15 12:00:00'), ('B', '2026-06-15 12:00:01'))
        self.assert_client(self.client('-n'))
        self.assertTrue(wait_until(lambda: len(daemon.downloads()) == 1))
        started = time.time()
        self.assertEqual(daemon.stop(), 0)
        # what was announced is downloaded before the client is gone
        self.assertGreater(time.time() - started, 2)
        self.assertEqual(daemon.downloads(), ['A', 'B'])


class SubscribeWithTimeZoneColumnTest(E2ETestCase):
    database = 'rtt_tz'

    def test_notify(self):
        self.start_server()
        daemon = self.start_daemon()
        subscriber = self.raw('writer')
        subscriber.call('subscribe')
        self.queue(('A', '2026-06-15 12:00:00+05:30'), ('B', '2026-06-15 06:30:00+00'), ('C', '2026-06-15 12:00:05+05:30'))
        self.assert_client(self.client('-n'))
        self.assert_downloads(daemon, ['A', 'B', 'C'])
        self.assertEqual([n['downloaded_at'] for n in subscriber.read()['result']['notify_d']],
                         [1781505000, 1781505001, 1781505005])


class AccessTest(E2ETestCase):
    def assert_not_authorized(self, cert):
        self.queue(('A', '2026-06-15 12:00:00'))
        for option in ['-n', '-r']:
            result = self.client(option, cert=cert)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (1, '', 'server error: Not authorized (-32001)\n'))
        raw = self.raw(cert)
        for method in ['subscribe', 'notify_d', 'request_space_report']:
            self.assertEqual(raw.call(method, request_id=3),
                             {'jsonrpc': '2.0', 'id': 3, 'error': {'code': -32001, 'message': 'Not authorized'}})
        # the client that may not subscribe says so and keeps trying, in case that is changed
        daemon = self.start_daemon(subscribes=False, cert=cert, RTT_SOCKET_TIMEOUT='1')
        self.assertTrue(wait_until(lambda: daemon.log().count('server error: Not authorized (-32001)') >= 2), daemon.log())
        self.assertIsNone(daemon.process.poll())
        self.assertEqual(daemon.downloads(), [])
        self.assert_responsive()
        # reading is for everybody with a certificate of the CA
        self.assert_client(self.client('1', cert=cert), '%d %s\n' % (len(TORRENTS), TORRENTS[-1]))
        self.assert_client(self.client('-q', cert=cert), 'A 2026-06-15_12:00:00\n')
        # and none of the attempts got through to the subscribed client
        self.assertEqual(self.log_count('sending '), 0)

    def test_email_not_allowed_to_write(self):
        self.start_server()
        subscriber = self.raw('writer')
        subscriber.call('subscribe')
        self.assert_not_authorized('reader')
        self.assertTrue(subscriber.silent(0.3))

    def test_certificate_without_email(self):
        self.start_server()
        self.assert_not_authorized('noemail')

    def test_nobody_allowed_to_write(self):
        self.start_server(RTT_WRITE_ALLOWED_EMAILS='')
        self.assert_not_authorized('writer')

    def test_allowed_emails_with_spaces(self):
        self.start_server(RTT_WRITE_ALLOWED_EMAILS=' someone@example.com , writer@example.com ,')
        self.assert_client(self.client('-n', cert='writer'))
        self.assertEqual(self.client('-n', cert='writer2').returncode, 1)

    def test_certificates_the_server_refuses(self):
        self.start_server()
        for cert in ['other_ca_writer', 'expired']:
            for args in [['1'], ['-q'], ['-n'], ['-r']]:
                result = self.client(*args, cert=cert)
                self.assertEqual((result.returncode, result.stdout), (1, ''), (cert, args))
                self.assertRegex(result.stderr, '^(ssl error: |conn reset: |connection closed)')
        # and no certificate at all
        with self.assertRaises((ssl.SSLError, OSError)):
            raw = self.raw(None)
            raw.request('list')
            if raw.read() is None:
                raise ssl.SSLError('connection closed')
        self.assert_responsive()
        self.assertEqual(self.log_count('client handled with response'), 1)

    def test_server_the_client_refuses(self):
        """The client talks to nobody but a server with a certificate of its CA."""
        self.start_server(RTT_CERT_FILE=FIXTURE.cert('server_other_ca'), RTT_CERT_KEY=FIXTURE.key('server_other_ca'))
        self.queue(('A', '2026-06-15 12:00:00'))
        for args in [['1'], ['-q'], ['-n'], ['-r']]:
            result = self.client(*args)
            self.assertEqual((result.returncode, result.stdout), (1, ''), args)
            self.assertIn('ssl error: ', result.stderr)
            self.assertIn('CERTIFICATE_VERIFY_FAILED', result.stderr)
        daemon = self.start_daemon(subscribes=False, RTT_SOCKET_TIMEOUT='1')
        self.assertTrue(wait_until(lambda: daemon.log().count('CERTIFICATE_VERIFY_FAILED') >= 2), daemon.log())
        self.assertEqual(daemon.downloads(), [])
        self.assertEqual(self.log_count('client handled with response'), 0)
        # unless that CA is the one the client trusts
        self.assert_client(self.client('1', RTT_CA_FILE=FIXTURE.cert('other_ca')), '%d %s\n' % (len(TORRENTS), TORRENTS[-1]))

    def test_server_name(self):
        self.start_server()
        expected = '%d %s\n' % (len(TORRENTS), TORRENTS[-1])
        self.assert_client(self.client('1', RTT_SERVER_NAME=''), expected)
        self.assert_client(self.client('1', RTT_SERVER_NAME='localhost'), expected)
        self.assert_client(self.client('1', RTT_SERVER_NAME='127.0.0.1'), expected)
        self.assert_client(self.client('1', RTT_SERVER_NAME='localhost', RTT_HOST='localhost'), expected)
        for name in ['other.example', '127.0.0.2']:
            result = self.client('1', RTT_SERVER_NAME=name)
            self.assertEqual((result.returncode, result.stdout), (1, ''), name)
            self.assertIn('CERTIFICATE_VERIFY_FAILED', result.stderr)
        # a certificate of the right CA for another name
        self.start_server(RTT_CERT_FILE=FIXTURE.cert('server_other_name'), RTT_CERT_KEY=FIXTURE.key('server_other_name'))
        self.assert_client(self.client('1'), expected)
        self.assert_client(self.client('1', RTT_SERVER_NAME='other.example'), expected)
        self.assertEqual(self.client('1', RTT_SERVER_NAME='localhost').returncode, 1)

    def test_missing_files(self):
        self.start_server()
        missing = os.path.join(self.clients, 'missing.pem')
        for setting in ['RTT_CA_FILE', 'RTT_CERT_FILE', 'RTT_CERT_KEY']:
            self.assert_client(self.client('1', **{setting: missing}), '', 1,
                               "[Errno 2] No such file or directory: '%s'\n" % missing)
            self.start_server(**{setting: missing})
            result = self.client('1')
            self.assertEqual((result.returncode, result.stdout), (1, ''), setting)
            self.wait_log("ssl setup failed: [Errno 2] No such file or directory: '%s'" % missing)

    def test_tls_versions(self):
        self.start_server()
        versions = [(ssl.TLSVersion.TLSv1_2, 'TLSv1.2')]
        # the newest version, unless the Python that runs the server is built with a library that has none
        if 'True' == subprocess.check_output(SERVER_CMD[:1] + ['-c', 'import ssl; print(ssl.HAS_TLSv1_3)']).decode().strip():
            versions.append((ssl.TLSVersion.TLSv1_3, 'TLSv1.3'))
            self.assertEqual(self.raw('reader').sock.version(), 'TLSv1.3')
        else:
            with self.assertRaises((ssl.SSLError, OSError)):
                self.raw('reader', tls=ssl.TLSVersion.TLSv1_3)
        for version, name in versions:
            raw = self.raw('reader', tls=version)
            self.assertEqual(raw.sock.version(), name)
            self.assertEqual(len(raw.call('list', {'limit': 2})['result']['torrents']), 2)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            for version in [ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1]:
                with self.assertRaises((ssl.SSLError, OSError, ValueError)):
                    self.raw('reader', tls=version)
        self.assert_responsive()

    def test_renewed_server_certificate(self):
        """A certificate replaced on disk is used for the next connection, without a restart."""
        cert, key = os.path.join(self.clients, 'server.pem'), os.path.join(self.clients, 'server.key')
        shutil.copy(FIXTURE.cert('server_other_name'), cert)
        shutil.copy(FIXTURE.key('server_other_name'), key)
        self.start_server(RTT_CERT_FILE=cert, RTT_CERT_KEY=key)
        self.assertEqual(self.client('1', RTT_SERVER_NAME='localhost').returncode, 1)
        shutil.copy(FIXTURE.cert('server'), cert)
        shutil.copy(FIXTURE.key('server'), key)
        self.assertEqual(self.client('1', RTT_SERVER_NAME='localhost').returncode, 0)
        # and one that is broken costs the connections made meanwhile, not the server
        with open(cert, 'w') as f:
            f.write('garbage')
        self.assertEqual(self.client('1').returncode, 1)
        shutil.copy(FIXTURE.cert('server'), cert)
        self.assertEqual(self.client('1').returncode, 0)


class RobustnessTest(E2ETestCase):
    def test_errors(self):
        self.start_server()
        raw = self.raw('writer')
        for request, code in [
                ({'jsonrpc': '2.0', 'method': 'nope', 'id': 1}, -32601),
                ({'jsonrpc': '2.0', 'method': 'report_space', 'id': 1}, -32601),
                ({'jsonrpc': '2.0', 'method': 'list', 'params': [1], 'id': 1}, -32602),
                ({'jsonrpc': '2.0', 'method': 'list', 'params': 'x', 'id': 1}, -32602),
                ({'jsonrpc': '2.0', 'method': 'list', 'params': None, 'id': 1}, -32602),
                ({'jsonrpc': '2.0', 'method': 'subscribe', 'params': 3, 'id': 1}, -32602),
                ({'jsonrpc': '2.0', 'method': 'list', 'params': {}}, -32600),
                ({'jsonrpc': '1.0', 'method': 'list', 'params': {}, 'id': 1}, -32600),
                ({'method': 'list', 'params': {}, 'id': 1}, -32600),
                ({'jsonrpc': '2.0', 'params': {}, 'id': 1}, -32600),
                ({'jsonrpc': '2.0', 'method': 7, 'id': 1}, -32600),
                ({'jsonrpc': '2.0', 'method': ['list'], 'id': 1}, -32600),
                ({'jsonrpc': '2.0', 'method': 'list', 'id': {'a': 1}}, -32600),
                ({}, -32600)]:
            raw.send(json.dumps(request))
            response = raw.read()
            self.assertEqual(response['error']['code'], code, request)
            self.assertEqual(response['id'], request.get('id') if isinstance(request.get('id'), int) else None)
        # the connection is as good as before
        self.assertEqual(len(raw.call('list', {'limit': 2}, 'x')['result']['torrents']), 2)
        self.assertEqual(raw.call('list', {'limit': 0}, None)['id'], None)

    def test_not_a_request(self):
        self.start_server()
        for data, code in [('[1]', -32600), ('"x"', -32600), ('123', -32600), ('null', -32600), ('hello', -32600),
                           ('GET / HTTP/1.1\r\n\r\n', -32600), (b'\xff\xfe', -32700), (b'{"a": "\xc3\x28"}', -32700),
                           ('{"a": "' + 'x' * 70000, -32700),
                           ('{"a": 1} trailing', -32600)]:
            raw = self.raw('reader')
            raw.send(data)
            response = raw.read()
            if b'trailing' in (data if isinstance(data, bytes) else data.encode('utf8')):
                # what came before the garbage is answered
                self.assertEqual(response['error']['code'], -32600)
                response = raw.read()
            self.assertEqual((response['error']['code'], response['id']), (code, None), data)
            # there is no telling where the next request would begin
            self.assertIsNone(raw.read(), data)
            self.assert_responsive()

    def test_deeply_nested_request(self):
        self.start_server()
        raw = self.raw('reader')
        raw.send('{"a":' * 5000 + '1' + '}' * 5000)
        # it depends on the version of Python whether this can be parsed at all
        self.assertIn(raw.read()['error']['code'], [-32600, -32700])
        self.assert_responsive()
        raw = self.raw('reader')
        raw.send('{"a":' + '[' * 60000)
        self.assert_responsive()

    def test_database_errors(self):
        self.start_server(RTT_DB_PASS='wrong')
        raw = self.raw('writer')
        for method in ['list', 'show_queue', 'notify_d']:
            self.assertEqual(raw.call(method, {}, 4),
                             {'jsonrpc': '2.0', 'id': 4, 'error': {'code': -32000, 'message': 'Database error'}})
        for args in [['1'], ['-q'], ['-n']]:
            result = self.client(*args)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (1, '', 'server error: Database error (-32000)\n'), args)
        self.assertIn('password authentication failed', self.server.log())
        # subscribing does not need the database
        self.assertEqual(raw.call('subscribe')['result'], {'subscribed': True})
        self.assertEqual(self.raw('writer2').call('request_space_report')['result'], {'requested': 1})

    def test_request_in_pieces(self):
        self.start_server()
        raw = self.raw('reader')
        request = json.dumps({'jsonrpc': '2.0', 'method': 'list', 'params': {'limit': 2, 'x': u'\u017c\u00f3\u0142w'}, 'id': 1})
        data = request.encode('utf8')
        for i in range(len(data)):
            raw.send(data[i:i + 1])
            if i in [0, 10, len(data) - 2]:
                self.assertTrue(raw.silent(0.2))
                # nobody has to wait for the rest of somebody else's request
                self.assert_responsive()
        self.assertEqual(len(raw.read()['result']['torrents']), 2)

    def test_requests_in_one_piece(self):
        self.start_server()
        raw = self.raw('reader')
        requests = [json.dumps({'jsonrpc': '2.0', 'method': 'list', 'params': {'limit': i}, 'id': i}) for i in range(1, 6)]
        # with the heartbeat of a subscribed client and the line ends of a file sent with openssl s_client around
        raw.send(' ' + requests[0] + requests[1] + ' \n' + requests[2] + '\r\n\t' + requests[3] + '  ' + requests[4][:10])
        for i in range(1, 5):
            response = raw.read()
            self.assertEqual((response['id'], len(response['result']['torrents'])), (i, i))
        self.assertTrue(raw.silent(0.3))
        raw.send(requests[4][10:] + '\n')
        self.assertEqual(raw.read()['id'], 5)

    def test_request_file(self):
        """request.json of the repository is a request the server answers."""
        self.start_server()
        raw = self.raw('reader')
        with open(os.path.join(REPO, 'request.json'), 'rb') as f:
            raw.send(f.read())
        response = raw.read()
        self.assertEqual((response['id'], len(response['result']['torrents'])), (3, 10))

    def test_silent_connections(self):
        """Connections which never say anything hold up nobody, and are closed after a while."""
        self.start_server(RTT_HANDSHAKE_TIMEOUT='1.5')
        started = time.time()
        silent = [Raw(self.server.port, connect_only=True) for i in range(20)]
        for raw in silent:
            self.addCleanup(raw.close)
        self.assert_responsive()
        self.assertEqual(self.log_count('handshake timeout'), 0)
        self.wait_log('removing due to handshake timeout', 20)
        self.assertLess(time.time() - started, 5)
        for raw in silent:
            raw.sock.settimeout(5)
            self.assertEqual(raw.sock.recv(1), b'')
        self.assert_responsive()

    def test_slow_handshake(self):
        self.start_server(RTT_HANDSHAKE_TIMEOUT='1.5')
        raw = Raw(self.server.port, connect_only=True)
        self.addCleanup(raw.close)
        # something like the beginning of a TLS handshake, and then nothing
        raw.send(b'\x16\x03\x01\x02\x00\x01\x00\x01')
        self.assert_responsive()
        self.wait_log('removing due to handshake timeout')
        garbage = Raw(self.server.port, connect_only=True)
        self.addCleanup(garbage.close)
        garbage.send(b'not TLS at all, this is. ' * 10)
        self.wait_log('handshake failed', 2)
        self.assert_responsive()

    def test_idle_connections(self):
        """A client that has nothing to say after the handshake holds up nobody either."""
        self.start_server()
        idle = [self.raw('reader') for i in range(20)]
        self.assert_responsive()
        self.assertEqual(len(idle[7].call('list', {'limit': 3})['result']['torrents']), 3)

    def test_unfinished_request(self):
        self.start_server()
        raw = self.raw('reader')
        raw.send('{"jsonrpc": "2.0", "method": "li')
        self.assert_responsive()
        raw.reset()
        self.assert_responsive()

    def test_client_gone_before_the_response(self):
        self.start_server()
        for i in range(5):
            raw = self.raw('reader')
            raw.request('list', {'limit': len(TORRENTS)})
            raw.reset()
        self.assert_responsive()
        # notify_d of the versions before this one: sent, and gone without waiting for anything
        subscriber = self.raw('writer')
        subscriber.call('subscribe')
        self.queue(('A', '2026-06-15 12:00:00'))
        notifier = self.raw('writer2')
        notifier.request('notify_d')
        notifier.close()
        self.assertEqual([n['entry'] for n in subscriber.read()['result']['notify_d']], ['A'])

    def test_large_response_to_a_slow_client(self):
        self.start_server()
        self.sql("INSERT INTO downloaded_queue (torrent) SELECT 'Filler.Show.S01E' || g || '.1080p.WEB.h264-SOMEGROUP"
                 ".with.a.long.name.to.pad.the.answer' FROM generate_series(1, 30000) g")
        slow = self.raw('reader')
        slow.request('show_queue', {'limit': 30000})
        time.sleep(1)
        # megabytes are waiting for the slow one; everybody else is served
        self.assert_responsive()
        self.assert_client(self.client('1'), '%d %s\n' % (len(TORRENTS), TORRENTS[-1]))
        queue = slow.read(60)['result']['queue']
        self.assertEqual(len(queue), 30000)
        self.assertTrue(queue[0]['file'].startswith('Filler.Show.S01E30000.'))
        # and the slow one is listened to again
        self.assertEqual(len(slow.call('list', {'limit': 2})['result']['torrents']), 2)

    def test_requests_without_taking_the_answers(self):
        """Requests are answered one by one, as fast as the client takes the answers: sending thousands of
        them at once and reading nothing costs the server one answer."""
        self.start_server(RTT_SEND_TIMEOUT='3')
        self.sql("INSERT INTO downloaded_queue (torrent) SELECT 'Filler.Show.S01E' || g || '.1080p.WEB.h264-SOMEGROUP"
                 ".with.a.long.name.to.pad.the.answer' FROM generate_series(1, 30000) g")
        flood = self.raw('reader')
        request = json.dumps({'jsonrpc': '2.0', 'method': 'show_queue', 'params': {'limit': 30000}, 'id': 1})
        flood.send(request * 3000)
        time.sleep(1)
        self.assert_responsive()
        self.assertEqual(self.log_count('client handled with response'), 2)  # the flood's first, and ours
        memory = int(subprocess.check_output(['ps', '-o', 'rss=', '-p', str(self.server.process.pid)]).decode())
        self.assertLess(memory, 300 * 1024)  # KiB; one answer is about 4 MiB
        self.wait_log('removing due to send timeout')
        self.assert_responsive()
        # a client that does take them gets them all, in order
        steady = self.raw('reader')
        steady.send(''.join(json.dumps({'jsonrpc': '2.0', 'method': 'list', 'params': {'limit': 1}, 'id': i})
                            for i in range(500)))
        self.assertEqual([steady.read()['id'] for i in range(500)], list(range(500)))

    def test_subscriber_that_does_not_read(self):
        self.start_server(RTT_SEND_TIMEOUT='2')
        self.sql("INSERT INTO downloaded_queue (torrent) SELECT 'Filler.Show.S01E' || g || '.1080p.WEB.h264-SOMEGROUP"
                 ".with.a.long.name.to.pad.the.answer' FROM generate_series(1, 30000) g")
        stuck = self.raw('writer')
        stuck.request('subscribe')
        with open(os.path.join(self.client_dir('daemon'), 'latest.txt'), 'w') as f:
            f.write('9999999999')  # it is the notifications that matter here, not 30000 downloads
        daemon = self.start_daemon(cert='writer2')
        for i in range(3):
            started = time.time()
            self.assert_client(self.client('-n'))
            self.assertLess(time.time() - started, 3)
            self.assert_responsive()
        # the one that reads got everything
        self.assertTrue(wait_until(lambda: daemon.log().count('notify_d: 30000 queued') >= 4), daemon.log()[-300:])
        # the one that does not is given up after a while
        self.wait_log('removing due to send timeout')
        self.assert_responsive()
        self.assertIsNone(daemon.process.poll())
        self.assertEqual(daemon.downloads(), [])

    def test_many_clients(self):
        self.start_server()
        results = []

        def run(i):
            try:
                raw = Raw(self.server.port, ['reader', 'writer', 'noemail'][i % 3])
                try:
                    for j in range(5):
                        response = raw.call('list', {'limit': i + 1}, i * 100 + j)
                        results.append((response['id'], len(response['result']['torrents'])) == (i * 100 + j, i + 1))
                finally:
                    raw.close()
            except Exception as e:
                results.append(e)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(results, [True] * 200)

    def test_too_many_clients(self):
        self.start_server()
        clients = []
        try:
            with self.assertRaises((OSError, ssl.SSLError)):
                for i in range(300):
                    clients.append(Raw(self.server.port, 'reader'))
                    clients[-1].call('list', {'limit': 0})
        finally:
            refused = len(clients)
            for raw in clients:
                raw.close()
        self.assertEqual(refused, 200)
        self.wait_log('too many clients')
        self.wait_log('removing due to close', 200)
        self.assert_responsive()

    def test_address_in_use(self):
        """A second server on the same port says so (and keeps trying), without disturbing the first."""
        first = self.start_server()
        log_path = os.path.join(self.clients, 'second.log')
        with open(log_path, 'wb') as log_file:
            second = spawn(SERVER_CMD, env=FIXTURE.server_env(first.port, RTT_DB_NAME=self.database),
                           stdout=log_file, stderr=log_file)
            try:
                self.assertTrue(wait_until(lambda: 'Address already in use' in read_file(log_path)), read_file(log_path))
                self.assertIsNone(second.poll())
            finally:
                second.terminate()
                second.wait()
        self.assert_responsive(first)


class ClientTest(E2ETestCase):
    """client.py and servers which do not behave like server.py."""

    def client_of(self, fake, *args, **settings):
        return self.client(*args, port=fake.port, **settings)

    def test_requests(self):
        """What the client sends is what the servers before this version understand, too."""
        requests = []

        def handler(tls):
            requests.append(read_request(tls))
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1,
                               'result': {'torrents': [], 'queue': [], 'notified': 0, 'requested': 0}}))

        fake = self.fake_server(handler)
        for args in [[], ['7'], ['-q'], ['-q', '3'], ['-n'], ['-r']]:
            self.assert_client(self.client_of(fake, *args), '')
        self.assertEqual(requests, [
            {'jsonrpc': '2.0', 'method': 'list', 'params': {'limit': 10}, 'id': 1},
            {'jsonrpc': '2.0', 'method': 'list', 'params': {'limit': 7}, 'id': 1},
            {'jsonrpc': '2.0', 'method': 'show_queue', 'params': {'limit': 10}, 'id': 1},
            {'jsonrpc': '2.0', 'method': 'show_queue', 'params': {'limit': 3}, 'id': 1},
            {'jsonrpc': '2.0', 'method': 'notify_d', 'id': 1},
            {'jsonrpc': '2.0', 'method': 'request_space_report', 'id': 1}])
        self.assertEqual(fake.errors, [])

    def test_response_in_pieces(self):
        response = frame({'jsonrpc': '2.0', 'id': 1,
                          'result': {'torrents': [{'id': 1, 'torrent': u'\u017c\u00f3\u0142w ' * 50}]}})

        def handler(tls):
            read_request(tls)
            for i in range(len(response)):
                tls.sendall(response[i:i + 1])

        self.assert_client(self.client_of(self.fake_server(handler), '1'), u'1 ' + u'\u017c\u00f3\u0142w ' * 50 + u'\n')

    def test_other_messages_before_the_response(self):
        """The servers before this version send what is meant for the subscribed clients to everybody."""
        def handler(tls):
            read_request(tls)
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': [
                {'entry': 'Not.For.Us', 'downloaded_at': 1781505000, 'vendor': None, 'season': None, 'episodes': None}]}})
                + frame({'jsonrpc': '2.0', 'id': 1, 'method': 'report_space'})
                + frame({'jsonrpc': '2.0', 'id': 1, 'result': {'torrents': [{'id': 5, 'torrent': 'The.Answer'}]}}))
            self.assertEqual(tls.recv(100), b'')

        fake = self.fake_server(handler)
        self.assert_client(self.client_of(fake, '1'), '5 The.Answer\n')
        self.assertEqual(os.listdir(self.client_dir('client')), ['dl'])
        self.assertEqual(fake.errors, [])

    def test_no_confirmation(self):
        """The servers before this version carry notify_d and request_space_report out and say nothing."""
        def handler(tls):
            read_request(tls)
            self.assertEqual(tls.recv(100), b'')

        fake = self.fake_server(handler)
        for option, timeout, at_least, at_most in [('-n', '60', 4.5, 8), ('-r', '1', 0.9, 4)]:
            started = time.time()
            self.assert_client(self.client_of(fake, option, RTT_SOCKET_TIMEOUT=timeout), '')
            self.assertTrue(at_least < time.time() - started < at_most, time.time() - started)
        self.assertEqual(fake.errors, [])

    def test_no_confirmation_but_other_messages(self):
        """Those servers also send what is meant for the subscribed clients to every connection: that must
        not keep a client waiting for its confirmation any longer."""
        def handler(tls):
            read_request(tls)
            try:
                for i in range(40):
                    tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': []}}))
                    time.sleep(0.25)
            except (ssl.SSLError, OSError):
                pass

        fake = self.fake_server(handler)
        started = time.time()
        self.assert_client(self.client_of(fake, '-n', RTT_SOCKET_TIMEOUT='2'), '')
        self.assertTrue(1.9 < time.time() - started < 5, time.time() - started)

    def test_errors(self):
        def handler(tls):
            request = read_request(tls)
            if 'list' == request['method']:
                tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32000, 'message': 'Database error'}}))
            elif 'show_queue' == request['method']:
                tls.sendall(b'HTTP/1.1 400 Bad Request\r\n\r\n')
            elif 'notify_d' == request['method']:
                tls.sendall(frame('[1, 2]'))

        fake = self.fake_server(handler)
        for args, expected in [(['1'], 'server error: Database error (-32000)\n'), (['-q'], 'invalid message from the server\n'),
                               (['-n'], 'invalid message from the server\n'), (['-r'], 'connection closed\n')]:
            self.assert_client(self.client_of(fake, *args), '', 1, expected)

    def test_no_server(self):
        port = free_port()
        for args in [['1'], ['-q'], ['-n'], ['-r']]:
            result = self.client(*args, port=port)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (1, '', 'conn refused: Connection refused\n'))

    def test_server_does_not_answer(self):
        def handler(tls):
            read_request(tls)
            tls.recv(100)

        fake = self.fake_server(handler)
        for args in [['1'], ['-q']]:
            started = time.time()
            self.assert_client(self.client_of(fake, *args, RTT_SOCKET_TIMEOUT='1'), '', 1, 'timed out\n')
            self.assertLess(time.time() - started, 5)

    def test_server_does_not_handshake(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.bind(('127.0.0.1', 0))
        sock.listen(5)
        started = time.time()
        result = self.client('1', port=sock.getsockname()[1], RTT_SOCKET_TIMEOUT='1')
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertIn('timed out', result.stderr)
        self.assertLess(time.time() - started, 5)

    def test_interrupt(self):
        """Ctrl-C and kill end a client that waits for a server which does not answer."""
        def handler(tls):
            read_request(tls)
            tls.recv(100)

        fake = self.fake_server(handler)
        for signum, expected in [(signal.SIGINT, 130), (signal.SIGTERM, -signal.SIGTERM)]:
            # (a process started in the background of a shell, like these tests may be, inherits "ignore" for
            # the interrupt signal; the client is to be seen the way it is when started from a terminal)
            process = spawn(CLIENT_CMD + ['1'], env=self.client_env('client', port=fake.port, RTT_SOCKET_TIMEOUT='60'),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
            self.addCleanup(process.kill)
            time.sleep(1)
            self.assertIsNone(process.poll())
            process.send_signal(signum)
            self.assertEqual(process.wait(5), expected)
            self.assertEqual(process.communicate(), (b'', b''))

    def subscribed(self, handler, **settings):
        fake = self.fake_server(handler)
        daemon = self.start_daemon(subscribes=False, port=fake.port, **settings)
        return fake, daemon

    def test_subscribed(self):
        """What a subscribed client is sent may arrive in any pieces."""
        received = []
        notification = {'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': [
            {'entry': 'A', 'downloaded_at': 1781505000, 'vendor': None, 'season': None, 'episodes': None},
            {'entry': 'B', 'downloaded_at': 1781505001, 'vendor': None, 'season': None, 'episodes': None}]}}
        later = {'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': notification['result']['notify_d'] + [
            {'entry': 'C', 'downloaded_at': 1781505002, 'vendor': None, 'season': None, 'episodes': None}]}}

        def handler(tls):
            received.append(read_request(tls))
            # everything at once
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': {'subscribed': True}}) + frame(notification)
                        + frame({'jsonrpc': '2.0', 'id': 42, 'method': 'report_space'}) + frame(later)[:30])
            received.append(read_request(tls))
            # and the rest byte by byte
            for byte in frame(later)[30:]:
                tls.sendall(bytes(bytearray([byte])))
            # then nothing: time for heartbeats
            received.append(tls.recv(100))
            received.append(tls.recv(100))

        fake, daemon = self.subscribed(handler, RTT_SOCKET_TIMEOUT='1')
        self.assert_downloads(daemon, ['A', 'B', 'C'], in_order=False)
        self.assertLess(daemon.downloads().index('A'), daemon.downloads().index('B'))
        self.assertTrue(wait_until(lambda: len(received) >= 4), received)
        received = received[:4]  # after that the client connects again
        self.assertEqual(received[0], {'jsonrpc': '2.0', 'method': 'subscribe', 'id': 1})
        space, unit = received[1]['params'].pop('space'), received[1]['params'].pop('unit')
        self.assertEqual(received[1], {'jsonrpc': '2.0', 'method': 'space_report', 'params': {}, 'id': 42})
        self.assertIn(unit, ['B', 'K', 'M', 'G', 'T', 'P'])
        self.assertTrue(isinstance(space, int) and 0 < space < 1024, space)
        self.assertEqual(received[2:], [b' ', b' '])
        self.assertEqual(fake.errors, [])
        self.assertEqual(read_file(os.path.join(daemon.dir, 'latest.txt')), '1781505002')

    def test_invalid_notifications(self):
        def handler(tls):
            read_request(tls)
            for notifications in [None, 'x', [{'entry': 'A'}, 'x', {'downloaded_at': 1781505000},
                                              {'entry': '', 'downloaded_at': 1781505001},
                                              {'entry': 7, 'downloaded_at': 1781505002},
                                              {'entry': 'B', 'downloaded_at': 'x'},
                                              {'entry': 'Good', 'downloaded_at': '1781505004'}]]:
                tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': notifications}}))
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': None}) + frame({'jsonrpc': '2.0', 'id': 1, 'method': 'nope'}))
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1,
                               'result': {'notify_d': [{'entry': 'Last', 'downloaded_at': 1781505005}]}}))
            tls.recv(100)

        fake, daemon = self.subscribed(handler)
        self.assert_downloads(daemon, ['Good', 'Last'], in_order=False)
        self.assertEqual(daemon.log().count('invalid notification'), 8)
        self.assertIsNone(daemon.process.poll())

    def test_latest_file(self):
        def handler(tls):
            read_request(tls)
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': [
                {'entry': 'Old', 'downloaded_at': 1781505000}, {'entry': 'Same', 'downloaded_at': 1781505001},
                {'entry': 'New', 'downloaded_at': 1781505002}]}}))
            tls.recv(100)

        latest = os.path.join(self.client_dir('daemon'), 'latest.txt')
        with open(latest, 'w') as f:
            f.write('1781505001\n')
        fake, daemon = self.subscribed(handler)
        self.assert_downloads(daemon, ['New'])
        self.assertEqual(read_file(latest), '1781505002')
        # a link stays a link
        daemon.stop()
        os.rename(latest, latest + '.real')
        os.symlink(latest + '.real', latest)
        with open(latest, 'w') as f:
            f.write('1781505000')
        daemon = self.start_daemon(subscribes=False, port=fake.port)
        self.assert_downloads(daemon, ['New', 'Same', 'New'])
        self.assertTrue(os.path.islink(latest))
        self.assertEqual(read_file(latest + '.real'), '1781505002')

    def test_latest_file_left_in_the_download_directory(self):
        """The versions which changed into RTT_CHDIR for their first download kept a relative RTT_LATEST_FILE
        there from then on, leaving the one in the start directory behind."""
        def handler(tls):
            read_request(tls)
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': [
                {'entry': 'Old', 'downloaded_at': 1781505000}, {'entry': 'Same', 'downloaded_at': 1781505001},
                {'entry': 'New', 'downloaded_at': 1781505002}]}}))
            tls.recv(100)

        start_dir = self.client_dir('daemon')
        with open(os.path.join(start_dir, 'latest.txt'), 'w') as f:
            f.write('1781504000')
        with open(os.path.join(start_dir, 'dl', 'latest.txt'), 'w') as f:
            f.write('1781505001')
        fake = self.fake_server(handler)
        daemon = self.start_daemon(subscribes=False, port=fake.port, cwd=start_dir, RTT_LATEST_FILE='./latest.txt',
                                   RTT_CHDIR='./dl')
        self.assert_downloads(daemon, ['New'])
        self.assertEqual(read_file(os.path.join(start_dir, 'latest.txt')), '1781505002')
        self.assertEqual(read_file(os.path.join(start_dir, 'dl', 'latest.txt')), '1781505001')

    def test_latest_file_in_a_directory_which_is_not_writable(self):
        def handler(tls):
            read_request(tls)
            tls.sendall(frame({'jsonrpc': '2.0', 'id': 1, 'result': {'notify_d': [{'entry': 'A', 'downloaded_at': 1781505000}]}}))
            tls.recv(100)

        directory = os.path.join(self.client_dir('daemon'), 'state')
        os.mkdir(directory)
        latest = os.path.join(directory, 'latest.txt')
        with open(latest, 'w') as f:
            f.write('5')
        os.chmod(directory, 0o555)
        self.addCleanup(os.chmod, directory, 0o755)
        if os.access(directory, os.W_OK):
            self.skipTest('running as root')
        fake, daemon = self.subscribed(handler, RTT_LATEST_FILE=latest, RTT_SOCKET_TIMEOUT='1')
        self.assert_downloads(daemon, ['A'])
        self.assertEqual(read_file(latest), '1781505000')
        # connected again and told the same: nothing new
        self.assertTrue(wait_until(lambda: daemon.log().count('notify_d: 1 queued, 0 new') >= 1), daemon.log())
        self.assertEqual(daemon.downloads(), ['A'])

    def test_server_closes(self):
        connections = []

        def handler(tls):
            connections.append(read_request(tls))
            if len(connections) == 2:
                tls.sendall(frame({'jsonrpc': '2.0', 'id': 1,
                                   'result': {'notify_d': [{'entry': 'A', 'downloaded_at': 1781505000}]}}))

        fake, daemon = self.subscribed(handler, RTT_SOCKET_TIMEOUT='1')
        # the message is taken before the connection is given up, and the client connects again
        self.assert_downloads(daemon, ['A'])
        self.assertTrue(wait_until(lambda: len(connections) >= 4))
        self.assertGreaterEqual(daemon.log().count('connection closed'), 3)


class ChurnTest(E2ETestCase):
    """Everything at once, at random (with a fixed seed): entries queued in bursts, notifications, clients and
    the server restarted, connections which misbehave. Whatever happens, in the end every client has
    downloaded every entry, and each one once."""

    def misbehave(self, rnd):
        kind = rnd.randrange(6)
        try:
            raw = Raw(self.server.port, [None, None, 'reader', 'reader', 'noemail', 'writer2'][kind], connect_only=kind < 2)
            self.addCleanup(raw.close)
            if 1 == kind:  # not TLS
                raw.send(os.urandom(rnd.randint(1, 300)))
            elif 2 == kind:  # not allowed
                for method in ['subscribe', 'notify_d', 'request_space_report']:
                    self.assertEqual(raw.call(method)['error']['code'], -32001)
            elif 3 == kind:  # half a request, and gone the hard way
                raw.send('{"jsonrpc": "2.0", "meth')
                raw.reset()
            elif 4 == kind:  # not a request
                raw.send(os.urandom(rnd.randint(1, 3000)))
            elif 5 == kind:  # subscribed, but never reading
                raw.request('subscribe')
            # and 0 never says anything
        except (OSError, ssl.SSLError):
            pass  # the server is being restarted

    def test_everything_is_downloaded_once(self):
        rnd = random.Random(int(os.environ.get('RTT_TEST_CHURN_SEED', 1)))
        deadline = time.time() + float(os.environ.get('RTT_TEST_CHURN_SECONDS', 15))
        settings = {'RTT_HANDSHAKE_TIMEOUT': '1', 'RTT_SEND_TIMEOUT': '2'}
        self.start_server(**settings)
        daemons = {}
        said = {}

        def start(name):
            daemons[name] = Daemon(self, name, cert=rnd.choice(['writer', 'writer2']), RTT_SOCKET_TIMEOUT='1',
                                   RTT_DOWNLOAD_CMD=os.path.join(FIXTURE.bin, 'txd_shell.sh'))
            self.addCleanup(daemons[name].stop, signal.SIGKILL)
            said[name] = len(daemons[name].log())

        for name in ['a', 'b', 'c', 'd']:
            start(name)
        expected = []
        while time.time() < deadline:
            action = rnd.random()
            if action < 0.40:
                for i in range(rnd.randint(1, 6)):  # mostly within the same second
                    name = rnd.choice(['Plain.Name.%d-GRP', 'With space %d', "Quote's %d", 'Semi;%d $(x) `y` | z'])
                    expected.append(name % len(expected))
                    if rnd.random() < 0.25:
                        self.assertEqual(self.run_server('-q', expected[-1]).returncode, 0)
                    else:
                        self.sql('INSERT INTO downloaded_queue (torrent) VALUES (%s)', (expected[-1],))
                if rnd.random() < 0.8:
                    self.client('-n', RTT_SOCKET_TIMEOUT='5')
            elif action < 0.55:
                name = rnd.choice(sorted(daemons))
                status = daemons[name].stop()
                # stopped before it had even started up it has done nothing, and has no say in how it ends
                self.assertTrue(0 == status or (-signal.SIGTERM == status and len(daemons[name].log()) == said[name]),
                                '%s: %r\n%s' % (name, status, daemons[name].log()[-2000:]))
                start(name)
            elif action < 0.62:
                self.server.stop()
                time.sleep(rnd.random() * rnd.randint(0, 1))
                self.start_server(port=self.server.port, **settings)
            elif action < 0.80:
                self.misbehave(rnd)
            elif action < 0.92:
                option = rnd.choice(['3', '-q', '-r'])
                result = self.client(option, cert='writer' if '-r' == option else 'reader', RTT_SOCKET_TIMEOUT='5')
                self.assertEqual((result.returncode, result.stderr), (0, ''), option)
            else:
                time.sleep(rnd.random() * 0.4)
        self.assert_client(self.client('-n'))
        for name in sorted(daemons):
            daemon = daemons[name]
            self.assertTrue(wait_until(lambda: len(daemon.downloads()) >= len(expected), 60),
                            '%s: %d of %d\n%s' % (name, len(daemon.downloads()), len(expected), daemon.log()[-2000:]))
        time.sleep(1)
        for name in sorted(daemons):
            self.assertEqual(sorted(daemons[name].downloads()), sorted(expected), name)
            self.assertEqual(read_file(os.path.join(daemons[name].dir, 'downloads.log.err')), '')
            self.assertEqual(os.listdir(os.path.join(daemons[name].dir, 'dl')), [])
            self.assertEqual(daemons[name].stop(), 0)
        self.assert_responsive()
        self.assertNotIn('Traceback', ''.join(server.log() for server in self.servers))


class LauncherTest(E2ETestCase):
    """start_server.sh and start_client.sh hand their arguments on as they are."""

    def launch(self, script, *args):
        directory = os.path.join(self.clients, 'launcher')
        if not os.path.isdir(directory):
            os.mkdir(directory)
            for name in ['start_server.sh', 'start_client.sh']:
                shutil.copy(os.path.join(REPO, name), directory)
            for name in ['server.py', 'client.py']:
                with open(os.path.join(directory, name), 'w') as f:
                    f.write(ARGS_PY)
            # what the arguments must not be mistaken for
            for name in ['1.mkv', 'S01E01 [1080p].mkv', 'x']:
                open(os.path.join(directory, name), 'w').close()
            os.mkdir(os.path.join(directory, 'bin'))
            os.symlink(os.path.realpath(sys.executable), os.path.join(directory, 'bin', 'python3'))
        env = FIXTURE.base_env()
        env['PATH'] = os.path.join(directory, 'bin') + os.pathsep + env['PATH']
        return subprocess.run([os.path.join(directory, script)] + list(args), cwd=directory, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf8', timeout=30)

    def test_arguments(self):
        for script in ['start_server.sh', 'start_client.sh']:
            for args in [[], ['-q', 'My Show  S01E01 [1080p].mkv'], ['-q', 'S01*'], ['-q', ''], ['-q', '?', "it's", '$HOME `x`'],
                         ['5'], ['-d']]:
                result = self.launch(script, *args)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, repr(args) + '\n', ''), script)

    def test_notify_runs_in_the_background(self):
        result = self.launch('start_client.sh', '-n')
        self.assertEqual((result.returncode, result.stderr), (0, ''))


if __name__ == '__main__':
    unittest.main()
