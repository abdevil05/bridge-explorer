"""Shared test fixtures.

Everything here runs without a devnet: the Beldex and EVM sides are replaced by small
fakes that replay recorded shapes.  That is deliberate -- the matching and reorg rules
are the part most likely to break silently, and a test that needs four hours of devnet
to run is a test nobody runs.
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures')


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as f:
        return json.load(f)


@pytest.fixture
def conn():
    """An empty in-memory index."""
    import db
    c = db.init(db.connect(':memory:'))
    yield c
    c.close()


class FakeBeldex:
    """A Beldex chain that can be rewritten, so a reorg can be tested.

    `blocks` is a list of {hash, timestamp, events}; the index of a block is its height.
    The four calls the indexer makes are served from it:
    get_info, gateway_get_history, get_block_headers_range and get_transactions.
    """

    def __init__(self, blocks=None, immutable_height=None, extras=None):
        self.blocks = list(blocks or [])
        self.immutable_height = immutable_height
        self.extras = dict(extras or {})
        self.calls = []

    # --- building a chain ---------------------------------------------------------

    def add_block(self, block_hash, events=(), timestamp=1700000000):
        self.blocks.append({'hash': block_hash, 'timestamp': timestamp,
                            'events': list(events)})
        return len(self.blocks) - 1

    def rewrite_from(self, height, blocks):
        """Replace everything at or above `height`: a reorg."""
        self.blocks = self.blocks[:height]
        for b in blocks:
            self.blocks.append(b)

    # --- the RPC surface ----------------------------------------------------------

    def get_info(self):
        info = {'height': len(self.blocks), 'nettype': 'devnet', 'version': 'test'}
        if self.immutable_height is not None:
            info['immutable_height'] = self.immutable_height
        return info

    def gateway_get_history(self, from_height, max_blocks):
        events = []
        h = from_height
        scanned = 0
        while h < len(self.blocks) and scanned < max_blocks and len(events) < 100:
            for e in self.blocks[h]['events']:
                events.append(dict(e, height=h))
            h += 1
            scanned += 1
        return {'events': events, 'next_height': h, 'top_height': len(self.blocks)}

    def headers_range(self, start, end):
        out = []
        for h in range(start, min(end + 1, len(self.blocks))):
            out.append({'height': h, 'hash': self.blocks[h]['hash'],
                        'timestamp': self.blocks[h]['timestamp']})
        return {'headers': out}

    def get_transactions(self, txids):
        txs = []
        for t in txids:
            extra = self.extras.get(t, {})
            txs.append({'tx_hash': t, 'fee': extra.get('fee', 0),
                        'extra': {k: v for k, v in extra.items() if k != 'fee'}})
        return {'txs': txs}

    # --- install over beldex_rpc ---------------------------------------------------

    def install(self, monkeypatch):
        import beldex_rpc

        chain = self

        class _F:
            def __init__(self, value):
                self.value = value

            def get(self):
                return self.value

        def _call(endpoint, args=None, **kwargs):
            chain.calls.append((endpoint, args))
            if endpoint == 'rpc.get_block_headers_range':
                return chain.headers_range(args['start_height'], args['end_height'])
            raise AssertionError('unexpected call ' + endpoint)

        monkeypatch.setattr(beldex_rpc, 'call', _call)
        monkeypatch.setattr(beldex_rpc, 'get_info',
                            lambda cache_seconds=1: _F(chain.get_info()))
        monkeypatch.setattr(
            beldex_rpc, 'gateway_get_history',
            lambda gw, from_height, max_blocks=None, max_events=None:
                _F(chain.gateway_get_history(from_height, max_blocks or 1000)))
        monkeypatch.setattr(beldex_rpc, 'get_transactions',
                            lambda txids, cache_seconds=None:
                                _F(chain.get_transactions(txids)))
        return chain


@pytest.fixture
def fake_beldex(monkeypatch):
    def make(**kwargs):
        return FakeBeldex(**kwargs).install(monkeypatch)
    return make


@pytest.fixture
def bridge_ok():
    """A bridge with nothing wrong: every wait reason must fall through to 'not yet'."""
    import matching
    return matching.bridge_status(
        {'registered': True, 'bridge_reserve': True, 'gateway_balance': 1000 * 10**9,
         'epoch_released': 0, 'release_cap': 250000 * 10**9,
         'per_tx_max': 50000 * 10**9, 'window_id': 7, 'window_blocks': 2880,
         'committee_threshold': 4, 'bridge_bond': 100000 * 10**9,
         'slashable_backing': 400000 * 10**9},
        {'registered': True, 'frozen': False},
        {31337: {'chain_id': 31337, 'name': 'devnet', 'paused': False,
                 'total_supply': 1000 * 10**9, 'window_mint_cap': 100000 * 10**9,
                 'minted_this_window': 0, 'per_tx_max': 50000 * 10**9,
                 'redemption_fee': 10**8, 'bond_backing_cap_limit': 0}})


@pytest.fixture
def devnet_chain():
    return {'chain_id': 31337, 'name': 'devnet', 'confirmations': 1}
