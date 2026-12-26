#!/usr/bin/env python3
import datetime
import json
import os
import select
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from threading import Lock, Thread

RTT_ENCODING = 'utf8'
RTT_RECV_SIZE = 16384
RTT_MAX_HEADER_SIZE = 4096
RTT_DEFAULT_LIMIT = 10
RTT_HOST = os.environ['RTT_HOST']
RTT_PORT = int(os.environ['RTT_PORT'])
RTT_CERT_FILE = os.environ['RTT_CERT_FILE']
RTT_CERT_KEY = os.environ['RTT_CERT_KEY']
RTT_CA_FILE = os.environ['RTT_CA_FILE']
RTT_SERVER_NAME = os.getenv('RTT_SERVER_NAME') or None
RTT_CHDIR = os.environ['RTT_CHDIR']
RTT_LATEST_FILE = os.environ['RTT_LATEST_FILE']
RTT_SOCKET_TIMEOUT = max(1, int(os.getenv('RTT_SOCKET_TIMEOUT', 60)))
RTT_ACK_TIMEOUT = min(5, RTT_SOCKET_TIMEOUT)
RTT_DOWNLOAD_CMD = os.getenv('RTT_DOWNLOAD_CMD', 'txd.sh')
RTT_UNITS = ['B', 'K', 'M', 'G', 'T', 'P', 'E', 'Z', 'Y']
RTT_UNITS_LEN = len(RTT_UNITS)
RTT_USAGE = '''usage: client.py [LIMIT]      list the latest LIMIT (default 10) torrents
       client.py -q [LIMIT]   show the latest LIMIT (default 10) entries of the download queue
       client.py -n           have the server announce the download queue to the subscribed clients
       client.py -r           ask the subscribed clients for their free space (reported in the server log)
       client.py -d           subscribe and download what the server announces, until stopped'''
RTT_stderr_lock = Lock()
RTT_stderr = sys.stderr
RTT_running = True
RTT_connecting = False
RTT_wakeup_fd = None


class Downloader(Thread):
    def __init__(self, entries):
        Thread.__init__(self)
        self.entries = entries

    def run(self):
        for entry in self.entries:
            # the download command hands its argument to a shell, so it gets the entry as one shell word
            cmd = [RTT_DOWNLOAD_CMD, shlex.quote(entry['entry'])]
            log(cmd)
            try:
                # cwd instead of os.chdir(): the relative paths of the configuration must stay valid
                status = subprocess.call(cmd, cwd=RTT_CHDIR)
                if status != 0:
                    log('download command exited with status ' + str(status) + ': ' + entry['entry'])
            except Exception as e:
                log(e)


def is_daemon():
    return len(sys.argv) == 2 and sys.argv[1] == '-d'


def is_notify_d():
    return len(sys.argv) == 2 and sys.argv[1] == '-n'


def is_request_space_report():
    return len(sys.argv) == 2 and sys.argv[1] == '-r'


def is_show_queue():
    return len(sys.argv) in [2, 3] and sys.argv[1] == '-q' and get_limit(2) is not None


def is_list():
    return len(sys.argv) in [1, 2] and get_limit() is not None


class Stopped(OSError):
    """An error of the kind the socket and ssl modules clean up after: they are what it interrupts."""


def handleSignal(signum, stack):
    global RTT_running
    RTT_running = False
    if RTT_connecting:
        raise Stopped()  # nothing but this gets it out of a connection attempt before that times out


def get_limit(pos=1):
    """The LIMIT argument: the default if it was not given, None if it is not a count."""
    if len(sys.argv) <= pos:
        return RTT_DEFAULT_LIMIT
    try:
        limit = int(sys.argv[pos])
    except ValueError:
        return None
    if limit < 0:
        return None
    return limit


def log(log_item):
    with RTT_stderr_lock:
        RTT_stderr.write(str(log_item) + '\n')
        RTT_stderr.flush()


def wait(seconds):
    """Sleeps, but only until a signal asks the client to stop."""
    fds_read = []
    if RTT_wakeup_fd is not None:
        fds_read.append(RTT_wakeup_fd)
    fds_read, fds_write, fds_error = select.select(fds_read, [], [], seconds)
    if RTT_wakeup_fd in fds_read:
        try:
            os.read(RTT_wakeup_fd, 512)
        except OSError:
            pass


def read_latest_tstamp(latest_file):
    try:
        with open(latest_file, 'rb') as f:
            return int(f.read().decode(RTT_ENCODING))
    except FileNotFoundError:
        pass  # nothing has been downloaded yet
    except Exception as e:
        log(e)
    return 0


def get_latest_tstamp():
    latest_tstamp = read_latest_tstamp(RTT_LATEST_FILE)
    if not os.path.isabs(RTT_LATEST_FILE):
        # the versions which changed into RTT_CHDIR for their first download kept the file there from then on
        legacy_file = os.path.join(RTT_CHDIR, RTT_LATEST_FILE)
        if os.path.abspath(legacy_file) != os.path.abspath(RTT_LATEST_FILE):
            latest_tstamp = max(latest_tstamp, read_latest_tstamp(legacy_file))
    return latest_tstamp


def update_latest_tstamp(latest_tstamp):
    data = str(latest_tstamp).encode(RTT_ENCODING)
    try:
        # written aside and renamed: a crash must not leave an empty file, which would count as "nothing
        # downloaded yet" and fetch the whole queue again
        latest_file = os.path.realpath(RTT_LATEST_FILE)
        tmp_file = latest_file + '.' + str(os.getpid()) + '.tmp'
        with os.fdopen(os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666), 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, latest_file)
    except Exception:
        # no second file may be created there: the plain way
        try:
            with open(RTT_LATEST_FILE, 'wb') as f:
                f.write(data)
        except Exception as e:
            log(e)


def get_free_space():
    free_bytes = shutil.disk_usage(RTT_CHDIR)[2]
    unit = 0
    while int(free_bytes / 1024) > 0:
        free_bytes /= 1024
        unit += 1
    if unit < RTT_UNITS_LEN:
        unit_str = RTT_UNITS[unit]
    else:
        unit_str = 'UNKNOWN'
    return (int(free_bytes), unit_str)


def send_request(ssl_socket, method, params=None, request_id=1):
    req = {'jsonrpc': '2.0', 'method': method}
    if params is not None:
        req['params'] = params
    req['id'] = request_id
    ssl_socket.sendall(json.dumps(req).encode(RTT_ENCODING))


def take_message(buf):
    """Takes the next message out of what was received: 'Content-Length: <n>', an empty line, <n> bytes of JSON.
    Returns None as long as that message is incomplete."""
    hdr_end_idx = buf.find(b'\r\n\r\n')
    if hdr_end_idx < 0:
        if len(buf) > RTT_MAX_HEADER_SIZE:
            raise ValueError('invalid message from the server')
        return None
    content_length = None
    for line in bytes(buf[:hdr_end_idx]).decode(RTT_ENCODING).split('\r\n'):
        name, colon, value = line.partition(':')
        if 'content-length' == name.strip().lower():
            content_length = int(value)
    if content_length is None or content_length < 0:
        raise ValueError('invalid message from the server')
    msg_end_idx = hdr_end_idx + 4 + content_length
    if len(buf) < msg_end_idx:
        return None
    msg = json.loads(bytes(buf[hdr_end_idx + 4:msg_end_idx]).decode(RTT_ENCODING))
    del buf[:msg_end_idx]
    if not isinstance(msg, dict):
        raise ValueError('invalid message from the server')
    return msg


def read_message(ssl_socket, buf, deadline=None):
    """Waits for the next message of the server. Returns None if the server closed the connection instead."""
    while True:
        msg = take_message(buf)
        if msg is not None:
            return msg
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout()
            ssl_socket.settimeout(remaining)
        data = ssl_socket.recv(RTT_RECV_SIZE)
        if len(data) < 1:
            return None
        buf += data


def receive(ssl_socket, buf):
    """Collects what the server has sent so far, without waiting for more.
    Returns False if the server closed the connection."""
    timeout = ssl_socket.gettimeout()
    ssl_socket.settimeout(0)
    try:
        while True:
            try:
                data = ssl_socket.recv(RTT_RECV_SIZE)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError, InterruptedError):
                return True
            if len(data) < 1:
                return False
            buf += data
    finally:
        ssl_socket.settimeout(timeout)


def get_error_str(msg):
    error = msg['error']
    if isinstance(error, dict):
        return str(error.get('message')) + ' (' + str(error.get('code')) + ')'
    return str(error)


def read_result(ssl_socket, buf, key, deadline=None):
    """Waits for the result of the request just sent. Returns None, having logged why, if there is none."""
    while True:
        msg = read_message(ssl_socket, buf, deadline)
        if msg is None:
            log('connection closed')
            return None
        if 'error' in msg:
            log('server error: ' + get_error_str(msg))
            return None
        result = msg.get('result')
        if isinstance(result, dict) and key in result:
            return result
        # anything else was not meant for us: older servers broadcast to every connected client


def process_notifications(notifications):
    if not isinstance(notifications, list):
        log('invalid notification: ' + str(notifications))
        return
    latest_tstamp = get_latest_tstamp()
    new_notifications = []
    for n in notifications:
        try:
            tstamp = int(n['downloaded_at'])
            if not isinstance(n['entry'], str) or len(n['entry']) < 1:
                raise ValueError('no entry')
        except Exception:
            log('invalid notification: ' + str(n))
            continue
        if tstamp > latest_tstamp:
            new_notifications.append(n)
            latest_tstamp = tstamp
    log('notify_d: ' + str(len(notifications)) + ' queued, ' + str(len(new_notifications)) + ' new')
    if len(new_notifications) > 0:
        update_latest_tstamp(latest_tstamp)
        Downloader(new_notifications).start()


def process_message(msg, ssl_socket):
    """Handles a message received while subscribed. Returns False if the subscription is over."""
    if 'error' in msg:
        log('server error: ' + get_error_str(msg))
        return False
    result = msg.get('result')
    if isinstance(result, dict):
        if 'notify_d' in result:
            process_notifications(result['notify_d'])
    elif 'report_space' == msg.get('method'):
        free_space = get_free_space()
        log('report_space: ' + str(free_space))
        send_request(ssl_socket, 'space_report', {'space': free_space[0], 'unit': free_space[1]}, msg.get('id'))
    return True


def method_with_limit(ssl_socket, buf, method, limit):
    send_request(ssl_socket, method, {'limit': limit})
    if 'list' == method:
        result = read_result(ssl_socket, buf, 'torrents')
        if result is None:
            return False
        for t in result['torrents']:
            print(str(t['id']) + ' ' + t['torrent'])
    else:
        result = read_result(ssl_socket, buf, 'queue')
        if result is None:
            return False
        for t in result['queue']:
            dt = datetime.datetime.fromtimestamp(t['downloaded_at'])
            print(str(t['file']) + ' ' + dt.isoformat(sep='_')[:19])
    return True


def method_subscribe(ssl_socket, buf):
    send_request(ssl_socket, 'subscribe')
    while RTT_running:
        fds_read = [ssl_socket]
        if RTT_wakeup_fd is not None:
            fds_read.append(RTT_wakeup_fd)
        fds_read, fds_write, fds_error = select.select(fds_read, [], [], RTT_SOCKET_TIMEOUT)
        if RTT_wakeup_fd in fds_read:
            wait(0)
        elif ssl_socket in fds_read:
            connected = receive(ssl_socket, buf)
            while True:
                msg = take_message(buf)
                if msg is None:
                    break
                if not process_message(msg, ssl_socket):
                    return False
            if not connected:
                log('connection closed')
                return False
        else:
            ssl_socket.sendall((' ').encode(RTT_ENCODING))
            so_err = ssl_socket.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if so_err != 0:
                log('socket error: %d' % so_err)
                return False
    return True


def method_notify(ssl_socket, buf, method, key):
    send_request(ssl_socket, method)
    try:
        return read_result(ssl_socket, buf, key, time.monotonic() + RTT_ACK_TIMEOUT) is not None
    except socket.timeout:
        return True  # older servers carry the request out without confirming it


def method_notify_d(ssl_socket, buf):
    return method_notify(ssl_socket, buf, 'notify_d', 'notified')


def method_request_space_report(ssl_socket, buf):
    return method_notify(ssl_socket, buf, 'request_space_report', 'requested')


def get_ssl_socket():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except (AttributeError, ValueError):
        context.options |= ssl.OP_NO_SSLv2 | ssl.OP_NO_SSLv3 | ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    # the server must present a certificate signed by RTT_CA_FILE; with RTT_SERVER_NAME set, that
    # certificate must also have been issued for this name
    context.check_hostname = RTT_SERVER_NAME is not None
    context.verify_mode = ssl.CERT_REQUIRED
    for path in [RTT_CA_FILE, RTT_CERT_FILE, RTT_CERT_KEY]:
        open(path, 'rb').close()  # the error of the ssl module would not say which file it is about
    context.load_verify_locations(RTT_CA_FILE)
    context.load_cert_chain(RTT_CERT_FILE, RTT_CERT_KEY)
    s = socket.create_connection((RTT_HOST, RTT_PORT), RTT_SOCKET_TIMEOUT)
    try:
        return context.wrap_socket(s, server_hostname=RTT_SERVER_NAME)
    except Exception:
        s.close()
        raise


def main():
    """Returns whether the server did what it was asked for."""
    global RTT_connecting
    ssl_socket = None
    try:
        RTT_connecting = True
        try:
            ssl_socket = get_ssl_socket()
        finally:
            RTT_connecting = False
        # A server which does not accept the certificate says so and closes the connection, with TLS 1.3 only
        # after the handshake is over for the client: reading first shows what it said, writing first would
        # only show that it is gone.
        buf = bytearray()
        if not receive(ssl_socket, buf):
            log('connection closed')
        elif is_notify_d():
            return method_notify_d(ssl_socket, buf)
        elif is_request_space_report():
            return method_request_space_report(ssl_socket, buf)
        elif is_show_queue():
            return method_with_limit(ssl_socket, buf, 'show_queue', get_limit(2))
        elif is_daemon():
            return method_subscribe(ssl_socket, buf)
        else:
            return method_with_limit(ssl_socket, buf, 'list', get_limit())
    except Stopped:
        pass
    except ssl.SSLError as e:
        log('ssl error: ' + str(e))
    except (ConnectionResetError, BrokenPipeError) as e:
        log('conn reset: ' + str(e.strerror or e))
    except ConnectionRefusedError as e:
        log('conn refused: ' + str(e.strerror or e))
    except socket.timeout:
        log('timed out')
    except Exception as e:
        log(e)
    finally:
        if ssl_socket is not None:
            ssl_socket.close()
    return False


if __name__ == '__main__':
    if is_daemon():
        # a signal makes the select() calls return at once instead of when their timeout is over
        RTT_wakeup_fd, wakeup_write_fd = os.pipe()
        os.set_blocking(RTT_wakeup_fd, False)
        os.set_blocking(wakeup_write_fd, False)
        signal.set_wakeup_fd(wakeup_write_fd)
        signal.signal(signal.SIGUSR1, handleSignal)
        signal.signal(signal.SIGINT, handleSignal)
        signal.signal(signal.SIGTERM, handleSignal)
        main()
        while RTT_running:
            log('waiting')
            wait(RTT_SOCKET_TIMEOUT)
            if RTT_running:
                main()
    elif is_notify_d() or is_request_space_report() or is_show_queue() or is_list():
        try:
            sys.exit(0 if main() else 1)
        except KeyboardInterrupt:
            sys.exit(130)
    else:
        sys.stderr.write(RTT_USAGE + '\n')
        sys.exit(0 if sys.argv[1] in ['-h', '--help'] else 2)
