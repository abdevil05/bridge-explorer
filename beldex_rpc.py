"""Talking to beldexd.

The Beldex blockchain explorer reaches beldexd over OxenMQ with `pylokimq` and wraps
each call in a `FutureJSON`, which runs requests in parallel and caches them briefly.
This module keeps that interface -- page code reads the same -- but can also speak the
plain HTTP `/json_rpc` interface, because `pylokimq` is built with beldexd rather than
installed from PyPI and is not always on hand.

The transport is chosen by the scheme of `config.beldexd_rpc`: `http(s)://` is HTTP,
`ipc://` and `tcp://` are LMQ.  Endpoints are named the LMQ way throughout
(`rpc.get_info`); the HTTP backend strips the category and posts the rest to
`/json_rpc`, which is the same RPC on the other side of a different socket.
"""

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

import config

# Shared cache, as in the explorer's lmq.py: keyed by endpoint + an optional fixed
# cache_key, and only reused when the arguments match the ones that filled it.  Entries
# are replaced, never purged, so a cache_key must never carry per-request data.
_cached = {}
_cached_args = {}
_cache_expiry = {}
_cache_lock = threading.Lock()


class RPCError(RuntimeError):
    pass


class _HTTPBackend:
    """beldexd's HTTP interface.

    `/json_rpc` carries the JSON-RPC 2.0 endpoints; a handful of legacy ones live at
    their own paths instead.  Only the former are used here.
    """

    def __init__(self, url):
        self.url = url.rstrip('/')
        self.session = requests.Session()
        # One worker pool for the whole process: a page fires every request it needs up
        # front and only then collects them, so they overlap the way FutureJSON's do.
        self.pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix='beldexrpc')

    def _call(self, endpoint, args, timeout):
        method = endpoint.split('.', 1)[1] if '.' in endpoint else endpoint
        body = {'jsonrpc': '2.0', 'id': '0', 'method': method}
        if args is not None:
            body['params'] = args
        r = self.session.post(self.url + '/json_rpc', json=body, timeout=timeout)
        if r.status_code != 200:
            raise RPCError('{} failed: HTTP {}'.format(endpoint, r.status_code))
        reply = r.json()
        if 'error' in reply:
            raise RPCError('{} failed: {}'.format(endpoint, reply['error']))
        return reply.get('result', {})

    def submit(self, endpoint, args, timeout):
        return self.pool.submit(self._call, endpoint, args, timeout)


class _LMQBackend:
    """beldexd over OxenMQ, the transport the Beldex explorer uses."""

    def __init__(self, url):
        import pylokimq  # noqa: F401  (only needed on this path)

        self.pylokimq = pylokimq
        self.lmq = pylokimq.LokiMQ(pylokimq.LogLevel.warn)
        self.lmq.max_message_size = 200 * 1024 * 1024
        self.lmq.start()
        self.conn = self.lmq.connect_remote(url)

    def submit(self, endpoint, args, timeout):
        payload = [] if args is None else [json.dumps(args).encode()]
        future = self.lmq.request_future(self.conn, endpoint, payload, timeout=timeout)

        class _Wrapper:
            def result(self):
                reply = future.get()
                if reply[0] != b'200':
                    raise RPCError('{} failed: got {}'.format(endpoint, reply))
                return json.loads(reply[1])

        return _Wrapper()


_backend = None
_backend_lock = threading.Lock()


def backend():
    """The process-wide connection to beldexd, opened on first use."""
    global _backend
    with _backend_lock:
        if _backend is None:
            url = config.beldexd_rpc
            if url.startswith('http://') or url.startswith('https://'):
                _backend = _HTTPBackend(url)
            elif url.startswith('ipc://') or url.startswith('tcp://'):
                _backend = _LMQBackend(url)
            else:
                raise RPCError(
                    'beldexd_rpc must start with http://, https://, ipc:// or tcp:// '
                    '(got {!r})'.format(url))
        return _backend


def reset_backend():
    """Drop the connection, so the next call reopens it.  For tests and config reloads."""
    global _backend
    with _backend_lock:
        _backend = None


class FutureJSON:
    """One beldexd RPC call, started now and collected later.

    Start every request a page needs before calling `.get()` on any of them and they
    run in parallel.  A reply is cached for `cache_seconds`, keyed on the endpoint plus
    `cache_key`, and reused only when the arguments match.

    endpoint       the LMQ-style endpoint name, e.g. 'rpc.get_info'
    cache_seconds  how long to keep the reply; None to not cache it
    cache_key      a *fixed* suffix, to keep separate caches of one endpoint.  Never
                   put per-request data in it: entries are replaced, not purged.
    args           the request parameters, as a dict
    fail_okay      don't complain on stderr when the call fails
    timeout        seconds to wait for the reply
    """

    def __init__(self, endpoint, cache_seconds=3, *, cache_key='', args=None,
                 fail_okay=False, timeout=10):
        self.endpoint = endpoint
        self.cache_key = endpoint + cache_key
        self.fail_okay = fail_okay
        self.json = None
        self.future = None
        self.error = None
        self.cache_seconds = cache_seconds
        self.args = args

        with _cache_lock:
            if (self.cache_key in _cached
                    and _cached_args[self.cache_key] == args
                    and _cache_expiry[self.cache_key] >= datetime.now()):
                self.json = _cached[self.cache_key]
                return

        self.future = backend().submit(endpoint, args, timeout)

    def get(self):
        """The reply, waiting for it if it has not arrived.  None if the call failed.

        Safe to call more than once.
        """
        if self.json is None and self.future is not None:
            try:
                self.json = self.future.result()
                if self.cache_seconds is not None:
                    with _cache_lock:
                        _cached[self.cache_key] = self.json
                        _cached_args[self.cache_key] = self.args
                        _cache_expiry[self.cache_key] = (
                            datetime.now() + timedelta(seconds=self.cache_seconds))
            except Exception as e:
                self.error = e
                if not self.fail_okay:
                    print('beldexd {} failed: {}'.format(self.endpoint, e), file=sys.stderr)
            finally:
                self.future = None
        return self.json


def call(endpoint, args=None, *, timeout=10, cache_seconds=None):
    """One request, start to finish.  Raises RPCError on failure.

    For the indexer and other code with nothing to overlap the wait with; pages should
    use FutureJSON so their requests run together.
    """
    f = FutureJSON(endpoint, cache_seconds, args=args, fail_okay=True, timeout=timeout)
    result = f.get()
    if result is None:
        raise RPCError('{} failed: {}'.format(endpoint, f.error)) from f.error
    return result


# --- the handful of bridge calls, named ------------------------------------------------
#
# Thin wrappers, so a field or endpoint name appears in exactly one place.

def get_info(cache_seconds=1):
    return FutureJSON('rpc.get_info', cache_seconds)


def get_gateway_info(gateway, cache_seconds=5):
    return FutureJSON('rpc.get_gateway_info', cache_seconds,
                      args={'gateway_address': gateway})


def get_all_gateways(cache_seconds=60):
    return FutureJSON('rpc.get_all_gateways', cache_seconds)


def bridge_get_reserves(gateway, cache_seconds=5):
    return FutureJSON('rpc.bridge_get_reserves', cache_seconds,
                      args={'gateway_id': gateway})


def bridge_get_committee(cache_seconds=30, height=None):
    args = {'height': height} if height else {}
    return FutureJSON('rpc.bridge_get_committee', cache_seconds,
                      cache_key='' if not height else ':h', args=args)


def bridge_get_seats(cache_seconds=30):
    return FutureJSON('rpc.bridge_get_seats', cache_seconds)


def bridge_get_standby(cache_seconds=30):
    return FutureJSON('rpc.bridge_get_standby', cache_seconds)


def gateway_get_history(gateway, from_height, max_blocks=None, max_events=None):
    args = {'gateway_id': gateway, 'from_height': from_height}
    if max_blocks:
        args['max_blocks'] = max_blocks
    if max_events:
        args['max_events'] = max_events
    return FutureJSON('rpc.gateway_get_history', None, args=args, timeout=60)


def get_transactions(txids, cache_seconds=None):
    """Transactions with their parsed tx_extra, which is where a release ref lives."""
    return FutureJSON('rpc.get_transactions', cache_seconds,
                      args={'tx_hashes': list(txids), 'tx_extra': True},
                      timeout=30)


def release_ref_status(gateway, refs, cache_seconds=5):
    """Ask the daemon directly whether each (chain_id, evm_txid, log_index) was released.

    `refs` is a list of (chain_id, evm_txid, log_index).  The daemon takes at most 512
    at a time.
    """
    refs = list(refs)
    return FutureJSON('rpc.gateway_release_ref_status', cache_seconds,
                      cache_key=':' + str(len(refs)),
                      args={'gateway_id': gateway,
                            'chain_ids': [r[0] for r in refs],
                            'evm_txids': [r[1] for r in refs],
                            'log_indices': [r[2] for r in refs]})


def find_bridge_gateway():
    """The gwB… address of the gateway holding the bridge reserve.

    Used when `config.gateway` is unset.  Every registered gateway is asked for its
    info and the one with `bridge_reserve` wins; if several carry the flag that is
    ambiguous and worth refusing rather than guessing, so the first is returned and the
    caller is told how many there were.

    Returns (address, count_of_bridge_reserve_gateways).
    """
    gateways = get_all_gateways().get() or {}
    infos = [(g, get_gateway_info(g['address'])) for g in gateways.get('gateways', [])]
    found = []
    for g, f in infos:
        info = f.get() or {}
        if info.get('registered') and info.get('bridge_reserve'):
            found.append(g['address'])
    return (found[0] if found else None), len(found)
