#!/usr/bin/env python3
import codecs
import collections
import datetime
import json
import os
import re
import select
import socket
import ssl
import subprocess
import sys
import time
import traceback
from threading import Lock

import psycopg2

RTT_ENCODING = 'utf8'
RTT_BACKLOG = 5
RTT_RECORD_SIZE = 16384  # a whole TLS record: reading that much never leaves decrypted data behind
RTT_MAX_READS = 16  # per client and select round, so one busy client cannot starve the others
RTT_MAX_REQUEST_SIZE = 8192
RTT_MAX_CLIENTS = 200
RTT_DEFAULT_LIMIT = 10
RTT_MAX_LIMIT = 2 ** 31 - 1
RTT_MAX_PURGE_WAIT = 60
RTT_HOST = os.environ['RTT_HOST']
RTT_PORT = int(os.environ['RTT_PORT'])
RTT_CERT_FILE = os.environ['RTT_CERT_FILE']
RTT_CERT_KEY = os.environ['RTT_CERT_KEY']
RTT_CA_FILE = os.environ['RTT_CA_FILE']
RTT_DB_NAME = os.environ['RTT_DB_NAME']
RTT_DB_USER = os.environ['RTT_DB_USER']
RTT_DB_PASS = os.environ['RTT_DB_PASS']
RTT_WRITE_ALLOWED_EMAILS = [e.strip() for e in os.environ['RTT_WRITE_ALLOWED_EMAILS'].split(',') if e.strip()]
RTT_NOTIFY_CMD = os.getenv('RTT_NOTIFY_CMD')
RTT_NOTIFY_ARGS = [a for a in os.getenv('RTT_NOTIFY_ARGS', '').split(':') if a]
RTT_HANDSHAKE_TIMEOUT = float(os.getenv('RTT_HANDSHAKE_TIMEOUT', 5))
RTT_SEND_TIMEOUT = float(os.getenv('RTT_SEND_TIMEOUT', 10))
RTT_RE_VENDOR = re.compile('-[a-z0-9]+\\.+torrent$', re.I)
RTT_RE_VEN_END = re.compile('\\.+torrent$', re.I)
RTT_RE_VENDOR2 = re.compile('-[a-z0-9]+$', re.I)
RTT_RE_EPISODE = re.compile('(\\.S[0-9]{2}E[0-9]{2}\\.)|(\\.S[0-9]{2}E[0-9]{2}-E?[0-9]{2}\\.)', re.I)
RTT_RE_SPACE_UNIT = re.compile('[A-Za-z]{1,16}')
RTT_RE_BLANK = re.compile('[ \\t\\r\\n]*')
RTT_ERR_PARSE = (-32700, 'Parse error')
RTT_ERR_INVALID_REQUEST = (-32600, 'Invalid Request')
RTT_ERR_METHOD_NOT_FOUND = (-32601, 'Method not found')
RTT_ERR_INVALID_PARAMS = (-32602, 'Invalid params')
RTT_ERR_DATABASE = (-32000, 'Database error')
RTT_ERR_NOT_AUTHORIZED = (-32001, 'Not authorized')
RTT_USAGE = '''usage: server.py              run the server
       server.py -q NAME...   add NAME to the download queue (and run RTT_NOTIFY_CMD)
       server.py --purge      empty the download queue'''
RTT_json_decoder = json.JSONDecoder()
RTT_stderr_lock = Lock()
RTT_stderr = sys.stderr


class Client(object):
    """One accepted connection. select() takes these directly, thanks to fileno()."""

    def __init__(self, sock, name):
        self.sock = sock
        self.name = name
        self.handshake_deadline = time.monotonic() + RTT_HANDSHAKE_TIMEOUT  # None once the TLS handshake is done
        self.want = None  # 'r' or 'w' while the TLS layer needs the socket readable or writable to go on
        self.write_auth = False
        self.subscribed = False
        self.closed = False
        self.decoder = codecs.getincrementaldecoder(RTT_ENCODING)()
        self.buffer = ''  # what was received after the last complete request
        self.requests = collections.deque()  # complete requests which are not answered yet
        self.error = None  # what to answer to whatever followed them, if that cannot be a request
        self.out = collections.deque()  # messages the client has not taken yet
        self.send_deadline = None  # when a client which does not take its messages is given up
        self.done = None  # why nothing more is read from the client: it is closed once it has its answers

    def fileno(self):
        return self.sock.fileno()


def is_purge():
    return len(sys.argv) == 2 and sys.argv[1] == '--purge'


def is_queue():
    return len(sys.argv) > 2 and sys.argv[1] == '-q'


def log(log_item):
    with RTT_stderr_lock:
        RTT_stderr.write(datetime.datetime.now().isoformat(sep='_')[5:19] + ': ' + str(log_item) + '\n')
        RTT_stderr.flush()


def get_client_log_str(client, address):
    return '(' + str(client.fileno()) + ',r ' + str(address[0]) + ')'


def get_details(t):
    vendor = season = episodes = None
    m = RTT_RE_VENDOR.search(t)
    if m is not None:
        vendor = m.group()[1:]
        vendor = RTT_RE_VEN_END.sub('', vendor)
    else:
        m = RTT_RE_VENDOR2.search(t)
        if m is not None:
            vendor = m.group()[1:]
    m = RTT_RE_EPISODE.search(t)
    if m is not None:
        episode = m.group()[1:-1]
        season = episode[1:3]
        episode = episode[4:]
        ep_idx = episode.find('-')
        if ep_idx >= 0:
            episodes = [episode[:ep_idx]]
            if episode[ep_idx + 1].lower() == 'e':
                episodes.append(episode[ep_idx + 2:])
            else:
                episodes.append(episode[ep_idx + 1:])
        else:
            episodes = [episode]
    return (vendor, season, episodes)


def db_connect():
    # The three settings are parts of a libpq connection string, as they always were: a value with spaces or
    # quotes has to be quoted for it ("'my password'"), and further settings may follow one ("rtt host=db").
    dsn = []
    if RTT_DB_NAME:
        dsn.append('dbname=' + RTT_DB_NAME)
    if RTT_DB_USER:
        dsn.append('user=' + RTT_DB_USER)
    if RTT_DB_PASS:
        dsn.append('password=' + RTT_DB_PASS)
    return psycopg2.connect(' '.join(dsn))


def db_query(sql, params=None):
    conn = db_connect()
    try:
        c = conn.cursor()
        c.execute(sql, params)
        rows = c.fetchall()
        c.close()
        return rows
    finally:
        conn.close()


def db_execute(sql, params=None):
    conn = db_connect()
    try:
        c = conn.cursor()
        c.execute(sql, params)
        c.close()
        conn.commit()
    finally:
        conn.close()


def get_torrents(n_limit):
    torrents = []
    for t in db_query('SELECT torrent,id FROM torrent ORDER BY id DESC LIMIT %s', (n_limit,))[::-1]:
        d = get_details(t[0])
        torrents.append({'id': t[1], 'torrent': t[0], 'vendor': d[0], 'season': d[1], 'episodes': d[2]})
    return torrents


def get_stamps(timestamps):
    """The downloaded_at values as the clients get them: seconds which increase along the queue.
    A client remembers the newest one it has acted upon and skips everything that is not newer, so two entries
    must never get the same: entries queued within one second (or after the clock was set back) get the next
    free second each. Which also means that a value can be ahead of the clock, see purge()."""
    stamps = []
    for timestamp in timestamps:
        stamp = int(time.mktime(timestamp.timetuple()))
        if len(stamps) > 0 and stamp <= stamps[-1]:
            stamp = stamps[-1] + 1
        stamps.append(stamp)
    return stamps


def get_from_queue():
    torrents = []
    rows = db_query('SELECT torrent,downloaded_at FROM downloaded_queue ORDER BY id')
    for t, stamp in zip(rows, get_stamps([t[1] for t in rows])):
        d = get_details(t[0])
        torrents.append({'entry': t[0], 'downloaded_at': stamp, 'vendor': d[0], 'season': d[1], 'episodes': d[2]})
    return torrents


def get_show_queue(n_limit):
    torrents = []
    # The cast makes the epoch right for both "timestamp" (taken as local time) and "timestamptz" columns.
    for t in db_query('SELECT torrent,CAST(FLOOR(EXTRACT(EPOCH FROM CAST(downloaded_at AS timestamptz))) AS bigint)'
                      ' FROM downloaded_queue ORDER BY id DESC LIMIT %s', (n_limit,)):
        torrents.append({'file': t[0], 'downloaded_at': t[1]})
    return torrents


def purge():
    while True:
        rows = db_query('SELECT id,downloaded_at,now() FROM downloaded_queue ORDER BY id')
        if len(rows) < 1:
            return
        # Whatever is queued from now on has to be newer for the clients than everything they were told about,
        # with nothing left in the queue to compare it to: not before the clock is past all of that.
        wait = get_stamps([t[1] for t in rows])[-1] - get_stamps([rows[-1][2]])[0] + 1
        if wait > RTT_MAX_PURGE_WAIT:
            # more than entries of the same second explain: an entry from the future, or a clock that was set back
            log('the queue was announced with times up to ' + str(wait) + ' s from now: what is queued until then'
                ' will be taken for old by the clients')
            wait = 0
        if wait < 1:
            db_execute('DELETE FROM downloaded_queue WHERE id <= %s', (rows[-1][0],))
            return
        log('waiting ' + str(wait) + ' s: the queue was announced with times up to then')
        time.sleep(wait)


def add_to_queue(torrent):
    db_execute('INSERT INTO downloaded_queue (torrent) VALUES(%s)', (torrent,))
    if RTT_NOTIFY_CMD:
        try:
            status = subprocess.call([RTT_NOTIFY_CMD] + RTT_NOTIFY_ARGS)
        except OSError as e:
            log('queued, but the notify command failed: ' + str(e))
            return False
        if status != 0:
            log('queued, but the notify command exited with status ' + str(status))
    return True


def get_json_response(result, request_id):
    json_obj = {}
    json_obj['jsonrpc'] = '2.0'
    json_obj['id'] = request_id
    json_obj['result'] = result
    return json_obj


def get_json_error(error, request_id):
    json_obj = {}
    json_obj['jsonrpc'] = '2.0'
    json_obj['id'] = request_id
    json_obj['error'] = {'code': error[0], 'message': error[1]}
    return json_obj


def get_json_request(method, request_id):
    json_obj = {}
    json_obj['jsonrpc'] = '2.0'
    json_obj['id'] = request_id
    json_obj['method'] = method
    return json_obj


def get_json_response_list(n_limit, request_id):
    torrents = get_torrents(n_limit)
    return get_json_response({'torrents': torrents}, request_id)


def get_json_response_show_queue(n_limit, request_id):
    torrents = get_show_queue(n_limit)
    return get_json_response({'queue': torrents}, request_id)


def get_json_response_notify_d(torrents, request_id):
    return get_json_response({'notify_d': torrents}, request_id)


def get_json_request_report_space():
    return get_json_request('report_space', 1)


def get_json_response_subscribe(request_id):
    return get_json_response({'subscribed': True}, request_id)


def prepare_response(response_json):
    response = json.dumps(response_json)
    encodedResponse = response.encode(RTT_ENCODING)
    respLen = len(encodedResponse)
    fullContent = 'Content-Length: ' + str(respLen) + "\r\n\r\n" + response
    return fullContent


def get_limit(params):
    try:
        limit = int(params['limit'])
    except Exception:
        return RTT_DEFAULT_LIMIT
    if limit < 0:
        return RTT_DEFAULT_LIMIT
    return min(limit, RTT_MAX_LIMIT)


def process_request(req, client, clients):
    """Handles one request and returns the messages to send back to the client that made it."""
    if not isinstance(req, dict):
        return [get_json_error(RTT_ERR_INVALID_REQUEST, None)]
    request_id = req.get('id')
    if isinstance(request_id, (dict, list)):
        return [get_json_error(RTT_ERR_INVALID_REQUEST, None)]
    method = req.get('method')
    if req.get('jsonrpc') != '2.0' or 'id' not in req or not isinstance(method, str):
        return [get_json_error(RTT_ERR_INVALID_REQUEST, request_id)]
    params = req.get('params', {})
    if not isinstance(params, dict):
        return [get_json_error(RTT_ERR_INVALID_PARAMS, request_id)]
    try:
        if 'list' == method:
            return [get_json_response_list(get_limit(params), request_id)]
        if 'show_queue' == method:
            return [get_json_response_show_queue(get_limit(params), request_id)]
        if 'space_report' == method:
            # the answer of a subscribed client to our report_space request, nothing to send back
            space = params.get('space')
            unit = params.get('unit')
            if isinstance(space, bool) or not isinstance(space, (int, float)) \
                    or not isinstance(unit, str) or RTT_RE_SPACE_UNIT.fullmatch(unit) is None:
                return [get_json_error(RTT_ERR_INVALID_PARAMS, request_id)]
            log('space report from: ' + client.name)
            log('free space: ' + str(space) + unit)
            return []
        if method not in ['notify_d', 'request_space_report', 'subscribe']:
            return [get_json_error(RTT_ERR_METHOD_NOT_FOUND, request_id)]
        if not client.write_auth:
            log(method + ' not authorized: ' + client.name)
            return [get_json_error(RTT_ERR_NOT_AUTHORIZED, request_id)]
        if 'notify_d' == method:
            log('notify_d')
            notification = get_json_response_notify_d(get_from_queue(), request_id)
            notified = broadcast(notification, 'n', client, clients)
            return [get_json_response({'notified': notified}, request_id)]
        if 'request_space_report' == method:
            log('request_space_report')
            requested = broadcast(get_json_request_report_space(), 'r', client, clients)
            return [get_json_response({'requested': requested}, request_id)]
        client.subscribed = True
        messages = [get_json_response_subscribe(request_id)]
        # whatever was queued while this client was away would otherwise wait for the next notify_d
        try:
            torrents = get_from_queue()
            if len(torrents) > 0:
                messages.append(get_json_response_notify_d(torrents, request_id))
        except psycopg2.Error as e:
            log('database error: ' + str(e).strip())
        log('client subscribed: ' + client.name)
        return messages
    except psycopg2.Error as e:
        log('database error: ' + str(e).strip())
        return [get_json_error(RTT_ERR_DATABASE, request_id)]


def get_ssl_context():
    # created for every connection, so that renewed certificates are picked up without a restart
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except (AttributeError, ValueError):
        context.options |= ssl.OP_NO_SSLv2 | ssl.OP_NO_SSLv3 | ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    context.options |= getattr(ssl, 'OP_NO_RENEGOTIATION', 0)
    try:
        context.num_tickets = 0  # connections are never resumed
    except (AttributeError, ValueError):
        pass
    context.verify_mode = ssl.CERT_REQUIRED
    for path in [RTT_CERT_FILE, RTT_CERT_KEY, RTT_CA_FILE]:
        open(path, 'rb').close()  # the error of the ssl module would not say which file it is about
    context.load_cert_chain(RTT_CERT_FILE, RTT_CERT_KEY)
    context.load_verify_locations(RTT_CA_FILE)
    return context


def is_write_authorized(ssl_client):
    cert = ssl_client.getpeercert()
    # log(cert)
    if cert is not None and 'subject' in cert.keys():
        for pair in cert['subject']:
            if len(pair) > 0:
                key, value = pair[0]
                if 'emailAddress' == key:
                    return value in RTT_WRITE_ALLOWED_EMAILS
    return False


def drop_client(client, reason):
    if not client.closed:
        log('removing due to ' + reason + ': ' + client.name)
        client.closed = True
        try:
            client.sock.close()
        except OSError:
            pass


def finish_client(client):
    """Closes a connection from which nothing more is read, once nothing is left to do for it."""
    if client.done is not None and len(client.requests) < 1 and client.error is None and len(client.out) < 1:
        drop_client(client, client.done)


def clean_clients(old_clients):
    clients = []
    now = time.monotonic()
    for c in old_clients:
        if not c.closed and c.handshake_deadline is not None and c.handshake_deadline <= now:
            drop_client(c, 'handshake timeout')
        if not c.closed and c.send_deadline is not None and c.send_deadline <= now:
            drop_client(c, 'send timeout')
        if not c.closed:
            clients.append(c)
    return clients


def accept_client(sock_server, clients):
    try:
        sock, address = sock_server.accept()
    except (BlockingIOError, InterruptedError):
        return
    except OSError as e:
        log('accept failed: ' + str(e))
        time.sleep(0.1)  # out of file descriptors: do not spin until some are freed
        return
    name = get_client_log_str(sock, address)
    log('accepted: ' + name)
    if len(clients) >= RTT_MAX_CLIENTS:
        log('too many clients, refusing: ' + name)
        sock.close()
        return
    try:
        sock.setblocking(False)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)  # a client that vanished is noticed some day
        ssl_sock = get_ssl_context().wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
    except Exception as e:
        log('ssl setup failed: ' + str(e))
        sock.close()
        return
    clients.append(Client(ssl_sock, name))


def do_handshake(client):
    """Continues the TLS handshake without ever waiting for the client. Returns True once it is complete."""
    try:
        client.sock.do_handshake()
    except ssl.SSLWantReadError:
        return False
    except ssl.SSLWantWriteError:
        client.want = 'w'
        return False
    except (ssl.SSLError, OSError) as e:
        log('handshake failed: ' + str(e))
        drop_client(client, 'error')
        return False
    client.handshake_deadline = None
    client.write_auth = is_write_authorized(client.sock)
    return True


def parse_requests(client):
    """Moves the complete requests out of what the client has sent so far.
    Returns the error to answer with if what follows them cannot become a request."""
    text = client.buffer
    idx = RTT_RE_BLANK.match(text).end()  # a single space is the heartbeat of a subscribed client
    error = None
    while idx < len(text):
        if text[idx] != '{':
            error = RTT_ERR_INVALID_REQUEST
            break
        try:
            req, idx = RTT_json_decoder.raw_decode(text, idx)
        except RecursionError:
            error = RTT_ERR_PARSE
            break
        except ValueError:
            if len(text) - idx > RTT_MAX_REQUEST_SIZE:
                error = RTT_ERR_PARSE
            break  # otherwise the rest of this request has not arrived yet
        client.requests.append(req)
        idx = RTT_RE_BLANK.match(text, idx).end()
    client.buffer = text[idx:]
    return error


def read_requests(client):
    """Reads what the client has sent, without waiting for more."""
    for i in range(RTT_MAX_READS):
        try:
            data = client.sock.recv(RTT_RECORD_SIZE)
        except ssl.SSLWantWriteError:
            client.want = 'w'
            return
        except (ssl.SSLWantReadError, BlockingIOError, InterruptedError):
            return
        except (ssl.SSLError, OSError) as e:
            log(e)
            client.done = 'error'
            return
        if len(data) < 1:
            client.done = 'close'
            return
        try:
            client.buffer += client.decoder.decode(data)
            client.error = parse_requests(client)
        except ValueError:
            client.error = RTT_ERR_PARSE
        if client.error is not None:
            client.done = 'invalid request'
            return


def send_pending(client):
    """Sends as much of what is queued for the client as it takes right now, the rest has to wait until
    select() says that it takes more. Returns False if the client is gone."""
    client.want = None
    while len(client.out) > 0:
        try:
            # One TLS record at a time, as an attempt which could not complete must be repeated with the same
            # data. And one message at a time: the clients before the one of this version expect every
            # message to begin where a record begins.
            sent = client.sock.send(bytes(client.out[0][:RTT_RECORD_SIZE]))
        except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError, InterruptedError) as e:
            if isinstance(e, ssl.SSLWantReadError):
                client.want = 'r'
            if client.send_deadline is None:
                client.send_deadline = time.monotonic() + RTT_SEND_TIMEOUT
            return True
        except (ssl.SSLError, OSError) as e:
            log('sending to ' + client.name + ' failed: ' + str(e))
            drop_client(client, 'error')
            return False
        client.send_deadline = None
        del client.out[0][:sent]
        if len(client.out[0]) < 1:
            client.out.popleft()
    return True


def send_message(client, message):
    """Returns False if the client is gone."""
    if client.closed:
        return False
    client.out.append(bytearray(prepare_response(message).encode(RTT_ENCODING)))
    return send_pending(client)


def broadcast(message, kind, sender, clients):
    """Sends the message to the subscribed clients, returns to how many."""
    count = 0
    for c in clients:
        if c is not sender and c.subscribed and not c.closed:
            log('sending ' + kind + ' to: ' + c.name)
            if send_message(c, message):
                count += 1
    return count


def handle_client(client):
    """Goes on with what the client was waiting for: select() found its socket ready for that."""
    client.want = None
    if client.handshake_deadline is not None and not do_handshake(client):
        return
    if len(client.out) > 0:
        send_pending(client)
    elif client.done is None and len(client.requests) < 1:
        read_requests(client)


def serve_client(client, clients):
    """Answers the next request of the client, unless it has not taken the answer to the previous one yet:
    one at a time, so that no client can keep the server busy, or make it collect answers nobody takes."""
    if client.handshake_deadline is not None or len(client.out) > 0:
        return
    if len(client.requests) > 0:
        # a request is carried out even if its sender is gone already (client.py -n of older versions)
        for message in process_request(client.requests.popleft(), client, clients):
            if send_message(client, message):
                log('client handled with response')
    elif client.error is not None:
        send_message(client, get_json_error(client.error, None))
        client.error = None
    if not client.closed:
        finish_client(client)


def main():
    sock_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    clients = []
    try:
        sock_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock_server.bind((RTT_HOST, RTT_PORT))
        sock_server.listen(RTT_BACKLOG)
        sock_server.setblocking(False)
        while True:
            clients = clean_clients(clients)
            fds_read = [sock_server]
            fds_write = []
            timeout = None
            deadlines = [d for c in clients for d in (c.handshake_deadline, c.send_deadline) if d is not None]
            if len(deadlines) > 0:
                timeout = max(0, min(deadlines) - time.monotonic())
            for c in clients:
                if 'w' == c.want or (c.want is None and len(c.out) > 0):
                    fds_write.append(c)
                elif 'r' == c.want or c.handshake_deadline is not None or (c.done is None and len(c.requests) < 1):
                    fds_read.append(c)
                else:
                    timeout = 0  # this one has requests to be answered: only look who else is ready
            fds_read, fds_write, _ = select.select(fds_read, fds_write, [], timeout)
            ready = set(fds_read + fds_write)
            if sock_server in ready:
                accept_client(sock_server, clients)
            for c in clients:
                try:
                    if c in ready and not c.closed:
                        handle_client(c)
                    if not c.closed:
                        serve_client(c, clients)
                except Exception:
                    # whatever went wrong with this client must not take the others down
                    log(traceback.format_exc())
                    drop_client(c, 'error')
    finally:
        for c in clients:
            drop_client(c, 'shutdown')
        sock_server.close()


if __name__ == '__main__':
    if is_purge() or is_queue():
        try:
            if is_purge():
                purge()
            elif len(' '.join(sys.argv[2:]).strip()) < 1:
                log('refusing to queue an empty name')
                sys.exit(2)
            elif not add_to_queue(' '.join(sys.argv[2:])):
                sys.exit(1)
        except psycopg2.Error as e:
            log(str(e).strip())
            sys.exit(1)
    elif len(sys.argv) > 1:
        sys.stderr.write(RTT_USAGE + '\n')
        sys.exit(0 if sys.argv[1] in ['-h', '--help'] else 2)
    else:
        log('PID: ' + str(os.getpid()))
        try:
            while True:
                try:
                    main()
                except Exception:
                    log(traceback.format_exc())
                time.sleep(60)
        except KeyboardInterrupt:
            sys.exit(130)
