"""Every page renders, with no daemon and no EVM node.

These are deliberately shallow: they assert a status code and a few strings, not layout.
Their job is to catch the faults that live in the gap between a query and a template --
a value the view forgets to convert, a macro fed a column that is NULL on this chain --
which the matching tests cannot see because they stop at the row.

The raw views (`/1`) are tested beside the normal ones because they take a different path
through the template: they hand the row straight to `tojson`, which a `sqlite3.Row` fails.
"""

import json

import pytest

import config
import db


DEP = 'a' * 64
REL = 'b' * 64
EVM = '0x' + 'c' * 64
ADDR = '0x' + '1' * 40
GW = 'gwDJqcH27h1ZQvDmawUJBTTTo5JjicWnm4ur1e1EN8Rv2cBKG1aFdn'


def _flat(html):
    """Page text with runs of whitespace collapsed, so assertions survive re-wrapping."""
    return ' '.join(html.split())


def _state():
    """What live_state() returns, with the bridge healthy and no EVM chain reachable."""
    import matching
    reserves = {'registered': True, 'bridge_reserve': True, 'frozen': False,
                'gateway_balance': 10 * 10**9, 'epoch_released': 5 * 10**9,
                'release_cap': 250_000 * 10**9, 'per_tx_max': 50_000 * 10**9,
                'window_id': 0, 'window_blocks': 2880, 'committee_threshold': 4,
                'bridge_bond': 100_000 * 10**9, 'slashable_backing': 400_000 * 10**9,
                'per_chain_wbdx': [], 'retained_from_window': 0, 'status': 'OK'}
    info = {'height': 800, 'immutable_height': 790, 'nettype': 'devnet',
            'version': '7.0.2-test'}
    return {'info': info, 'tip': 799, 'frontier': 790, 'frontier_source': 'checkpoint',
            'reserves': reserves, 'gateway_info': None, 'gateway': GW,
            'chain_state': {}, 'bridge': matching.bridge_status(reserves, None, {})}


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = str(tmp_path / 'pages.sqlite3')
    conn = db.init(db.connect(path))
    db.put_deposit(conn, {'txid': DEP, 'out_index': 1, 'height': 700,
                          'block_hash': 'h700', 'timestamp': 1700000000,
                          'amount': 10 * 10**9, 'has_memo': 1})
    db.put_withdrawal(conn, {'txid': REL, 'height': 750, 'block_hash': 'h750',
                             'timestamp': 1700000900, 'amount_in': 5 * 10**9,
                             'fee': 10**8, 'ref_chain_id': 31337,
                             'ref_evm_txid': EVM, 'ref_log_index': 1})
    conn.commit()

    monkeypatch.setattr(config, 'database', path)
    monkeypatch.setattr(config, 'evm_chains', [])
    import explorer
    monkeypatch.setattr(explorer, '_gateway', GW)
    monkeypatch.setattr(explorer, 'live_state', lambda fresh=False: _state())
    explorer.app.config['TESTING'] = True
    return explorer.app.test_client()


@pytest.mark.parametrize('url', [
    '/', '/page/2', '/autorefresh/30', '/search', '/reserves', '/reserves/1',
    '/committee', '/committee/1', '/events', '/events/page/2',
    '/deposit/' + DEP, '/deposit/' + DEP + '/1', '/deposit/' + DEP + '/1/1',
    '/release/' + REL, '/release/' + REL + '/1',
    '/address/' + ADDR, '/address/' + ADDR + '/1',
    '/beldex-address/' + GW, '/qr/' + GW, '/style.css',
    '/api/status', '/api/reserves', '/api/committee', '/api/events', '/api/transfers',
])
def test_page_renders(client, url):
    r = client.get(url)
    assert r.status_code == 200, '{} returned {}'.format(url, r.status_code)


def test_the_raw_release_view_serialises_its_row(client):
    """A sqlite3.Row is not JSON serialisable; the view owes the template a dict."""
    r = client.get('/release/' + REL + '/1')
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert '"ref_log_index": 1' in body
    assert REL in body


def test_an_unknown_id_is_a_404_not_a_500(client):
    assert client.get('/deposit/' + '0' * 64).status_code == 404
    assert client.get('/release/' + 'f' * 64).status_code == 404


def test_pasting_the_evm_hash_lands_on_the_release_that_paid_it(client):
    """With only the Beldex side indexed, the burn's hash must still find the transfer."""
    r = client.get('/search?value=' + EVM)
    assert r.status_code == 302
    assert r.headers['Location'].endswith('/release/' + REL)

    r = client.get('/redeem/' + EVM + '/1')
    assert r.status_code == 302
    assert r.headers['Location'].endswith('/release/' + REL)

    r = client.get('/api/transfer/redeem/' + EVM + '/1')
    assert r.status_code == 200
    body = json.loads(r.get_data(as_text=True))
    assert body['redeems'] == []
    assert body['releases'][0]['txid'] == REL


def test_the_home_page_owns_up_to_a_release_its_redeem_table_cannot_show(client):
    """The redeem table is anchored on the EVM burn, so a lone release falls out of it.

    Left alone the page contradicts itself: the footer counts the withdrawal, the table
    says there is nothing.  Say which it is and how to reach it.
    """
    body = _flat(client.get('/').get_data(as_text=True))
    assert 'No redeems indexed yet' in body
    assert '1 gateway release whose burn is not indexed' in body


def test_the_note_is_absent_once_both_sides_are_indexed(client, tmp_path):
    import db as _db
    import config as _config
    conn = _db.connect(_config.database)
    _db.put_redeem(conn, {'chain_id': 31337, 'tx_hash': EVM, 'log_index': 1,
                          'block_number': 40, 'block_hash': '0xb',
                          'timestamp': 1700000800, 'from_addr': ADDR,
                          'amount': 5 * 10**9, 'beldex_addr': 'bxc…'})
    conn.commit()
    assert _db.unmatched_release_count(conn) == 0
    assert 'whose burn is not indexed' not in _flat(client.get('/').get_data(as_text=True))


def _state_with_unreadable_chain():
    """live_state() when the EVM endpoint is down: the chain is known, its supply is not."""
    import matching
    st = _state()
    chain_state = {31337: {'chain_id': 31337, 'name': 'devnet',
                           'contract': '0x' + 'e' * 40,
                           'error': 'connection refused'}}
    st['chain_state'] = chain_state
    st['bridge'] = matching.bridge_status(st['reserves'], None, chain_state)
    return st


@pytest.fixture
def client_chain_down(client, monkeypatch):
    import explorer
    monkeypatch.setattr(explorer, 'live_state',
                        lambda fresh=False: _state_with_unreadable_chain())
    return client


@pytest.mark.parametrize('url', ['/', '/reserves', '/api/status', '/api/reserves'])
def test_pages_render_with_a_chain_that_cannot_be_read(client_chain_down, url):
    """A None difference must not meet a `> 0` in a template."""
    assert client_chain_down.get(url).status_code == 200


def test_the_pages_say_unknown_rather_than_zero(client_chain_down):
    for url in ('/', '/reserves'):
        body = _flat(client_chain_down.get(url).get_data(as_text=True))
        assert 'unknown' in body
        assert 'could not be read' in body


def test_the_api_reports_the_supply_as_unknown(client_chain_down):
    b = json.loads(client_chain_down.get('/api/status').get_data(as_text=True))['bridge']
    assert b['total_supply'] is None
    assert b['difference'] is None
    assert b['supply_complete'] is False
    assert b['unreadable_chains'] == [31337]


# --- before the indexer has ever run ------------------------------------------------

@pytest.fixture
def client_no_index(client, monkeypatch, tmp_path):
    """The web app up, the index file not written yet: a fresh deployment."""
    import config as _config
    monkeypatch.setattr(_config, 'database', str(tmp_path / 'not-written-yet.sqlite3'))
    import db as _db
    _db._local.__dict__.clear()         # drop this thread's cached connection
    return client


@pytest.mark.parametrize('url', ['/', '/reserves', '/events', '/deposit/' + DEP])
def test_a_missing_index_is_a_503_page_not_a_crash(client_no_index, url):
    """sqlite's "unable to open database file" used to make every page a 500."""
    r = client_no_index.get(url)
    assert r.status_code == 503
    assert 'has not been built yet' in _flat(r.get_data(as_text=True))


def test_a_missing_index_answers_the_api_in_json(client_no_index):
    r = client_no_index.get('/api/transfers')
    assert r.status_code == 503
    assert json.loads(r.get_data(as_text=True))['error'] == 'no index yet'


def test_orphaned_wal_files_do_not_block_a_fresh_index(tmp_path):
    """`rm devnet.sqlite3` leaves -wal/-shm behind; they must not stop the next run."""
    import db as _db
    p = str(tmp_path / 'idx.sqlite3')
    (tmp_path / 'idx.sqlite3-wal').write_bytes(b'')
    (tmp_path / 'idx.sqlite3-shm').write_bytes(b'\0' * 32768)
    conn = _db.init(_db.connect(p))
    assert conn.execute('select count(*) from bdx_deposit').fetchone()[0] == 0
    conn.close()


def test_the_transfer_list_carries_each_transfer_s_status(client):
    """Without this a caller needs one extra request per transfer to learn anything."""
    body = json.loads(client.get('/api/transfers').get_data(as_text=True))
    assert body['deposits'], 'the fixture has a deposit'
    d = body['deposits'][0]
    assert 'status' in d, '/api/transfers must say where each transfer stands'
    assert d['status']['label']
    assert 'state' in d['status'] and 'steps' in d['status']


def test_an_old_unminted_deposit_is_flagged_on_both_pages(client):
    """The fixture deposit is from 2023 and has no mint, so it is long overdue.

    The overview carries the badge only; the explanation of what the wait means lives on
    the deposit page, where someone has already decided they care about this transfer.
    """
    home = _flat(client.get('/').get_data(as_text=True))
    assert 'overdue' in home          # the badge beside the row's status pill

    page = _flat(client.get('/deposit/' + DEP + '/1').get_data(as_text=True))
    assert 'Overdue' in page
    assert 'rotated since' in page


def test_a_memoless_deposit_is_not_called_overdue(client, tmp_path, monkeypatch):
    """A plain payment to the gateway is not a late bridge transfer."""
    path = str(tmp_path / 'nomemo.sqlite3')
    conn = db.init(db.connect(path))
    db.put_deposit(conn, {'txid': DEP, 'out_index': 1, 'height': 700,
                          'block_hash': 'h700', 'timestamp': 1700000000,
                          'amount': 10 * 10**9, 'has_memo': 0})
    conn.commit()
    monkeypatch.setattr(config, 'database', path)

    home = _flat(client.get('/').get_data(as_text=True))
    assert 'overdue' not in home

    page = _flat(client.get('/deposit/' + DEP + '/1').get_data(as_text=True))
    assert 'Overdue' not in page
    assert 'no bridge memo' in page


def test_an_unfound_beldex_txid_is_not_called_an_evm_hash(client):
    """The moment a user is most anxious is the moment this page was least useful.

    A Beldex transaction id and an EVM transaction hash are both 32 bytes, and only the
    `0x` tells them apart.  Checking for an EVM hash first meant someone who had just
    deposited BDX, pasted the id their wallet gave them and found nothing was told it
    looked like an EVM transaction hash and offered EVM reasons -- none of which was the
    actual one, that their deposit was still in the mempool.
    """
    absent = '0123456789abcdef' * 4          # not any id the fixtures hold
    r = client.get('/search?value=' + absent)
    assert r.status_code == 404
    body = _flat(r.get_data(as_text=True))
    assert 'looks like a Beldex transaction id' in body
    assert 'looks like an EVM transaction hash' not in body
    # The likeliest reason has to be the first one offered, not a footnote.
    assert 'may not be in a block yet' in body
    assert body.index('may not be in a block yet') < body.index('not have paid the bridge gateway')


def test_an_evm_hash_with_its_prefix_is_still_described_as_one(client):
    r = client.get('/search?value=0x' + '0123456789abcdef' * 4)
    assert r.status_code == 404
    body = _flat(r.get_data(as_text=True))
    assert 'looks like an EVM transaction hash' in body
    assert 'looks like a Beldex transaction id' not in body


# --- what a chain's configuration may tell a reader ----------------------------------
#
# The config is operator-written and is attached to rows that templates render and the
# API serialises.  `rpc` is an endpoint the operator chose, and the hosted providers
# (Alchemy, Infura, QuickNode) put the API key in the URL path, so publishing it hands
# out a credential.  These pin the allowlist rather than the single field: a config key
# added later must be named before it can reach a reader.

CHAIN_SERIALISING_URLS = ['/api/transfers', '/api/status', '/api/events', '/api/reserves',
                          '/', '/events', '/reserves/1', '/committee/1']


@pytest.fixture
def client_with_chain(tmp_path, monkeypatch):
    """A client whose one chain carries a provider URL with a key in its path."""
    import explorer
    secret = 'https://eth-mainnet.g.alchemy.com/v2/SECRET_KEY_abcdef123456'
    cfg = {'chain_id': 31337, 'name': 'devnet', 'rpc': [secret],
           'contract': '0x' + 'e' * 40, 'deploy_block': 0, 'confirmations': 1,
           'tx_url': None, 'address_url': None}

    class _FakeChain:
        def __init__(self, c):
            self.cfg = dict(c)
            self.chain_id = c['chain_id']
            self.name = c['name']

        def tip(self):
            return 10

        def balance_of(self, _a):
            return 0

    monkeypatch.setattr(explorer, '_chains', {31337: _FakeChain(cfg)})
    path = str(tmp_path / 'sec.sqlite3')
    conn = db.init(db.connect(path))
    db.put_redeem(conn, {'chain_id': 31337, 'tx_hash': EVM, 'log_index': 1,
                         'block_number': 10, 'block_hash': 'h10', 'timestamp': 1700000000,
                         'from_addr': ADDR, 'amount': 10 ** 9, 'fee': 0,
                         'beldex_addr': GW})
    conn.commit()
    monkeypatch.setattr(config, 'database', path)
    monkeypatch.setattr(explorer, '_gateway', GW)
    monkeypatch.setattr(explorer, 'live_state', lambda fresh=False: _state())
    explorer.app.config['TESTING'] = True
    return explorer.app.test_client(), secret


@pytest.mark.parametrize('url', CHAIN_SERIALISING_URLS)
def test_a_configured_rpc_endpoint_is_never_published(client_with_chain, url):
    client, secret = client_with_chain
    body = client.get(url).get_data(as_text=True)
    assert secret not in body, '{} published the configured RPC URL'.format(url)
    assert 'SECRET_KEY_abcdef123456' not in body
    assert 'alchemy' not in body.lower()


def test_the_chain_view_is_an_allowlist_not_a_blocklist(client_with_chain):
    """A field added to the config later must be named before it reaches a reader."""
    import explorer
    explorer._chains[31337].cfg['new_operator_secret'] = 'do-not-publish'
    shown = explorer.chain_cfg(31337)
    assert 'new_operator_secret' not in shown
    assert 'rpc' not in shown
    assert set(shown) <= set(explorer.PUBLIC_CHAIN_FIELDS)
    # and it still carries what the pages and matching actually read
    assert shown['name'] == 'devnet' and shown['confirmations'] == 1


# --- numbers that arrive from a URL --------------------------------------------------

def test_an_enormous_page_number_is_not_a_500(client):
    """page x per_page used to leave SQLite's integer range: a 500 anyone could ask for."""
    for url in ('/page/999999999999999999999999', '/events/page/999999999999999999999999'):
        assert client.get(url).status_code == 200, url


def test_a_negative_limit_cannot_lift_the_cap(client):
    """SQLite reads a negative LIMIT as no limit, so the cap must have a floor too."""
    import explorer
    with explorer.app.test_request_context('/api/transfers?limit=-1'):
        assert explorer.bounded_arg('limit', 50, 1, 100) == 1
    with explorer.app.test_request_context('/api/transfers?limit=99999999999999999999'):
        assert explorer.bounded_arg('limit', 50, 1, 100) == 100


def test_a_nonsense_limit_is_the_default_not_a_500(client):
    assert client.get('/api/transfers?limit=abc').status_code == 200
    import explorer
    with explorer.app.test_request_context('/api/transfers?limit=abc'):
        assert explorer.bounded_arg('limit', 50, 1, 100) == 50


# --- what the committee reply may tell a reader --------------------------------------

def test_the_committee_mesh_address_book_is_never_published(client, monkeypatch):
    """`ips` and `x25519_keys` are the signer's peer address book, not explorer content.

    Mainnet needs 14 of 20 to sign, so seven unreachable members stall the bridge; the
    membership is public by necessity, where the members *are* is a separate disclosure.
    """
    import beldex_rpc

    full = {'epoch': 23, 'height': 2760, 'members': ['a' * 64] * 6,
            'signer_keys': ['b' * 64] * 6, 'ips': ['203.0.113.7'] * 6,
            'x25519_keys': ['c' * 64] * 6, 'threshold': 4, 'size': 6,
            'active': True, 'status': 'OK'}

    class _F:
        def get(self):
            return dict(full)

    monkeypatch.setattr(beldex_rpc, 'bridge_get_committee',
                        lambda cache_seconds=30, height=None: _F())
    for url in ('/api/committee', '/committee', '/committee/1', '/'):
        body = client.get(url).get_data(as_text=True)
        assert '203.0.113.7' not in body, '{} published a member IP'.format(url)
        assert 'c' * 64 not in body, '{} published a mesh key'.format(url)
        assert 'b' * 64 not in body, '{} published a signer transport key'.format(url)
    # what the page is for still arrives
    assert 'a' * 64 in client.get('/committee/1').get_data(as_text=True)


def test_the_committee_view_is_an_allowlist(client):
    import explorer
    shown = explorer.public_committee({'epoch': 1, 'members': [], 'ips': ['x'],
                                       'a_field_added_later': 'secret'})
    assert set(shown) <= set(explorer.PUBLIC_COMMITTEE_FIELDS)
    assert 'ips' not in shown and 'a_field_added_later' not in shown
    assert explorer.public_committee(None) is None    # an unreadable daemon stays None


# --- response headers ----------------------------------------------------------------

def test_every_page_carries_the_security_headers(client):
    for url in ('/', '/committee', '/api/status', '/style.css'):
        h = client.get(url).headers
        assert h.get('X-Content-Type-Options') == 'nosniff', url
        assert h.get('X-Frame-Options') == 'DENY', url
        assert h.get('Referrer-Policy') == 'no-referrer', url
        assert "script-src 'none'" in h.get('Content-Security-Policy', ''), url


def test_the_csp_allows_exactly_what_the_pages_load(client):
    """The explorer ships no JavaScript, so script-src is 'none' rather than 'self'."""
    csp = client.get('/').headers['Content-Security-Policy']
    assert "script-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp and "base-uri 'none'" in csp
    # the fonts the stylesheet imports must still be reachable
    assert 'https://fonts.googleapis.com' in csp and 'https://fonts.gstatic.com' in csp


def test_cors_is_the_api_s_and_not_every_page_s(client):
    assert client.get('/api/status').headers.get('Access-Control-Allow-Origin') == '*'
    for url in ('/', '/committee', '/style.css'):
        assert 'Access-Control-Allow-Origin' not in client.get(url).headers, url
