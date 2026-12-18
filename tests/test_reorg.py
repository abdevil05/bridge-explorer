"""Surviving a restart and a reorg without double-counting.

The index is a cache of two chains, and the only thing that makes a rewind possible is
that every row carries the hash of the block it came from.  These tests rewrite the fake
chain under the indexer and check that what it had believed is actually withdrawn --
not merely overwritten, which would leave an orphaned row behind forever.
"""

import config
import db
import indexer


GW = 'gwTest'


def deposit_event(txid, out_index=0, amount=10**9, memo=True):
    e = {'txid': txid, 'type': 'deposit', 'out_index': out_index, 'amount': amount}
    if memo:
        e['enc_memo'] = 'ff' * 32
        e['tx_pubkey'] = 'aa' * 32
    return e


def withdrawal_event(txid, amount=10**9):
    return {'txid': txid, 'type': 'withdrawal', 'amount': amount}


def build(fake_beldex, heights, **kwargs):
    chain = fake_beldex(**kwargs)
    for i, events in enumerate(heights):
        chain.add_block('hash{}'.format(i), events)
    return chain


def test_indexes_forward_and_stops_at_the_tip(conn, fake_beldex):
    chain = build(fake_beldex, [[], [deposit_event('a' * 64)], []],
                  immutable_height=2)
    indexer.poll_beldex(conn, GW)
    rows = db.recent_deposits(conn)
    assert len(rows) == 1
    assert rows[0]['txid'] == 'a' * 64
    assert db.get_cursor(conn, 'beldex')['height'] == 3


def test_rescanning_the_same_blocks_does_not_double_count(conn, fake_beldex):
    """Every write is an upsert on the natural key, so a repeated scan is free."""
    chain = build(fake_beldex, [[deposit_event('a' * 64)]], immutable_height=0)
    indexer.poll_beldex(conn, GW)
    db.set_cursor(conn, 'beldex', 0, 0, 1, 0)      # pretend the cursor was lost
    indexer.poll_beldex(conn, GW)
    assert len(db.recent_deposits(conn)) == 1


def test_a_restart_resumes_from_the_cursor(conn, fake_beldex):
    chain = build(fake_beldex, [[deposit_event('a' * 64)]], immutable_height=0)
    indexer.poll_beldex(conn, GW)
    height = db.get_cursor(conn, 'beldex')['height']

    chain.add_block('hash1', [deposit_event('b' * 64)])
    indexer.poll_beldex(conn, GW)

    assert db.get_cursor(conn, 'beldex')['height'] > height
    assert {r['txid'] for r in db.recent_deposits(conn)} == {'a' * 64, 'b' * 64}


def test_a_reorg_drops_the_orphaned_deposit(conn, fake_beldex):
    """The whole point: a deposit that was reorged away must not stay on the page."""
    chain = build(fake_beldex,
                  [[], [deposit_event('a' * 64)], [deposit_event('b' * 64)]],
                  immutable_height=0)
    indexer.poll_beldex(conn, GW)
    assert {r['txid'] for r in db.recent_deposits(conn)} == {'a' * 64, 'b' * 64}

    # Heights 1 and 2 are replaced: 'a' never happened, 'c' did.
    chain.rewrite_from(1, [
        {'hash': 'hash1-new', 'timestamp': 1700000000, 'events': [deposit_event('c' * 64)]},
        {'hash': 'hash2-new', 'timestamp': 1700000000, 'events': []},
    ])
    indexer.poll_beldex(conn, GW)

    txids = {r['txid'] for r in db.recent_deposits(conn)}
    assert txids == {'c' * 64}, 'orphaned deposits must be deleted, not left behind'


def test_a_reorg_rewinds_the_cursor_so_the_new_blocks_are_read(conn, fake_beldex):
    chain = build(fake_beldex, [[], [deposit_event('a' * 64)]], immutable_height=0)
    indexer.poll_beldex(conn, GW)

    chain.rewrite_from(1, [
        {'hash': 'hash1-new', 'timestamp': 1700000000, 'events': [deposit_event('c' * 64)]},
    ])
    indexer.poll_beldex(conn, GW)
    assert db.get_cursor(conn, 'beldex')['height'] == 2
    assert len(db.recent_deposits(conn)) == 1


def test_a_reorg_that_restores_the_same_transfer_keeps_exactly_one_row(conn, fake_beldex):
    """A tx mined again at a different height is the same transfer, not a second one."""
    chain = build(fake_beldex, [[], [deposit_event('a' * 64)]], immutable_height=0)
    indexer.poll_beldex(conn, GW)

    chain.rewrite_from(1, [
        {'hash': 'hash1-new', 'timestamp': 1700000000, 'events': []},
        {'hash': 'hash2-new', 'timestamp': 1700000000, 'events': [deposit_event('a' * 64)]},
    ])
    indexer.poll_beldex(conn, GW)

    rows = db.recent_deposits(conn)
    assert len(rows) == 1
    assert rows[0]['height'] == 2, 'the row must follow the tx to its new height'


def test_the_rewind_window_reaches_past_the_frontier(conn, fake_beldex, monkeypatch):
    """Hashes are kept below the finality frontier too, not just above it.

    A frontier is a claim, not a guarantee the explorer can verify. Keeping
    `config.reorg_depth` blocks regardless means a reorg deeper than the chain's own
    declared finality is still caught rather than silently believed.
    """
    monkeypatch.setattr(config, 'reorg_depth', 6)
    chain = build(fake_beldex, [[] for _ in range(20)], immutable_height=18)
    indexer.poll_beldex(conn, GW)

    kept = db.known_blocks(conn, 'beldex', 0)
    # tip is 19, so the window starts at 19 - 6 + 1 = 14, well below the frontier of 18.
    assert min(kept) == 14, kept
    assert max(kept) == 19, kept


def test_hashes_below_the_window_are_dropped(conn, fake_beldex, monkeypatch):
    """Otherwise the block table grows for the life of the chain, for nothing."""
    monkeypatch.setattr(config, 'reorg_depth', 4)
    chain = build(fake_beldex, [[] for _ in range(30)], immutable_height=29)
    indexer.poll_beldex(conn, GW)
    assert len(db.known_blocks(conn, 'beldex', 0)) == 4


def test_an_empty_block_still_gets_its_hash_recorded(conn, fake_beldex, monkeypatch):
    """The reorg case that is easy to miss.

    A block with no bridge activity is recorded anyway, because a reorg can replace it
    with one that pays the gateway -- and by then the cursor is past it, so without the
    hash that deposit is lost for good.
    """
    monkeypatch.setattr(config, 'reorg_depth', 10)
    chain = build(fake_beldex, [[], [], []], immutable_height=2)
    indexer.poll_beldex(conn, GW)
    assert db.known_blocks(conn, 'beldex', 0) == {0: 'hash0', 1: 'hash1', 2: 'hash2'}

    # Height 1 was empty; it is replaced by a block carrying a deposit.
    chain.rewrite_from(1, [
        {'hash': 'hash1-new', 'timestamp': 1, 'events': [deposit_event('a' * 64)]},
        {'hash': 'hash2-new', 'timestamp': 1, 'events': []},
    ])
    indexer.poll_beldex(conn, GW)

    rows = db.recent_deposits(conn)
    assert len(rows) == 1 and rows[0]['height'] == 1, (
        'a deposit appearing in a reorged empty block must still be indexed')


def test_a_withdrawal_keeps_its_release_ref(conn, fake_beldex):
    """The ref is the only public link between a redeem and its release."""
    chain = build(fake_beldex, [[withdrawal_event('d' * 64, 5 * 10**9)]],
                  immutable_height=0,
                  extras={'d' * 64: {
                      'fee': 10**8,
                      'gateway_release_ref': {'version': 1, 'chain_id': 31337,
                                              'evm_txid': 'e' * 64, 'log_index': 2}}})
    indexer.poll_beldex(conn, GW)

    w = db.withdrawal(conn, 'd' * 64)
    assert w['ref_chain_id'] == 31337
    assert w['ref_log_index'] == 2
    # The daemon writes the EVM txid bare, the EVM side 0x-prefixed.  They must be
    # stored the same way or the join silently matches nothing at all.
    assert w['ref_evm_txid'] == '0x' + 'e' * 64
    assert w['fee'] == 10**8


def test_a_reorged_withdrawal_releases_its_redeem_again(conn, fake_beldex):
    """A release that was reorged away must stop showing its redeem as released."""
    evm_tx = '0x' + 'e' * 64
    db.put_redeem(conn, {'chain_id': 31337, 'tx_hash': evm_tx, 'log_index': 2,
                         'block_number': 5, 'block_hash': '0xb', 'timestamp': 1,
                         'from_addr': '0x' + '2' * 40, 'amount': 5 * 10**9,
                         'beldex_addr': 'bxcTest'})

    chain = build(fake_beldex, [[], [withdrawal_event('d' * 64, 5 * 10**9)]],
                  immutable_height=0,
                  extras={'d' * 64: {
                      'fee': 10**8,
                      'gateway_release_ref': {'version': 1, 'chain_id': 31337,
                                              'evm_txid': 'e' * 64, 'log_index': 2}}})
    indexer.poll_beldex(conn, GW)
    assert db.redeem(conn, evm_tx, 2)[0]['release_txid'] == 'd' * 64

    chain.rewrite_from(1, [{'hash': 'hash1-new', 'timestamp': 1, 'events': []}])
    indexer.poll_beldex(conn, GW)
    assert db.redeem(conn, evm_tx, 2)[0]['release_txid'] is None


def test_evm_rollback_removes_mints_redeems_and_events(conn):
    """One chain's rollback must not touch another's rows."""
    for chain_id in (31337, 56):
        db.put_mint(conn, {'chain_id': chain_id, 'tx_hash': '0xa', 'log_index': 0,
                           'block_number': 10, 'block_hash': '0xb', 'timestamp': 1,
                           'to_addr': '0x1', 'amount': 1, 'beldex_txid': 'f' * 64,
                           'output_index': 0})
        db.put_event(conn, {'chain_id': chain_id, 'tx_hash': '0xa', 'log_index': 1,
                            'block_number': 10, 'block_hash': '0xb', 'timestamp': 1,
                            'name': 'Paused_', 'args': '{}'})

    db.rollback_evm(conn, 31337, 10)

    remaining = conn.execute('SELECT chain_id FROM evm_mint').fetchall()
    assert [r['chain_id'] for r in remaining] == [56]
    remaining = conn.execute('SELECT chain_id FROM evm_event').fetchall()
    assert [r['chain_id'] for r in remaining] == [56]


def test_schema_version_mismatch_is_refused(tmp_path):
    """Re-indexing is cheap; reading a foreign schema as if it were ours is not."""
    import pytest
    path = str(tmp_path / 'x.sqlite3')
    c = db.init(db.connect(path))
    c.execute('PRAGMA user_version = 99')
    c.close()

    c2 = db.connect(path)
    with pytest.raises(RuntimeError, match='re-index'):
        db.init(c2)
    c2.close()


# --- a chain that is not the chain we indexed --------------------------------------

class FakeEvm:
    """The smallest EVM chain the indexer will talk to: hashes, a tip, and no logs.

    Blocks are `{number: hash}`.  Replacing that dict is how a test says "this chain
    id now answers for a different chain", which is what a rebuilt devnet, an RPC
    re-pointed at another node, or a node restored from an older snapshot all look
    like from here.
    """

    name = 'fake'
    chain_id = 31337
    deploy_block = 0

    def __init__(self, blocks):
        self.blocks = dict(blocks)

    def tip(self):
        return max(self.blocks)

    def frontier(self):
        return self.tip()

    def block_hash(self, number):
        return self.blocks[number]          # KeyError: the block is not on this chain

    def logs(self, from_block, to_block):
        return []

    def block_timestamps(self, numbers):
        return {}


def _mint_count(conn):
    return conn.execute('SELECT count(*) FROM evm_mint').fetchone()[0]


def _evm_cursor(conn):
    return db.get_cursor(conn, 'evm:31337', default=0)


def test_a_chain_shorter_than_the_cursor_does_not_freeze_the_index(conn, monkeypatch):
    """The failure this guards against is silent, and permanent.

    A chain does not shrink, so a tip below the cursor means this chain id is no
    longer answering for the chain that was indexed.  Writing the cursor back above
    the tip would make every later poll return without scanning anything -- the index
    would stop dead with no page saying so.

    The rewind window is deliberately short here, so that the hashes kept from the
    old chain all sit *above* the new chain's tip.  That is the case the hash check
    alone cannot rescue: it finds its mismatch at the lowest block it still
    remembers, which is already past the end of the chain now answering.
    """
    monkeypatch.setattr(config, 'reorg_depth', 5)
    chain = FakeEvm({n: 'old{}'.format(n) for n in range(0, 41)})
    indexer.poll_evm(conn, chain)
    assert _evm_cursor(conn)['height'] == 41

    # A row from the chain that is about to disappear.
    db.put_mint(conn, {'chain_id': 31337, 'tx_hash': '0x' + 'a' * 64, 'log_index': 0,
                       'block_number': 30, 'block_hash': 'old30', 'timestamp': 1,
                       'to_addr': '0x' + 'b' * 40, 'amount': 10 ** 9,
                       'beldex_txid': 'c' * 64, 'output_index': 1})
    assert _mint_count(conn) == 1

    # The same chain id, rebuilt from genesis: five blocks, none of them ours.
    chain.blocks = {n: 'new{}'.format(n) for n in range(0, 5)}
    indexer.poll_evm(conn, chain)

    cursor = _evm_cursor(conn)
    assert cursor['height'] <= chain.tip() + 1, (
        'the cursor must never be left above the tip: {}'.format(dict(cursor)))
    assert _mint_count(conn) == 0, 'a row from the old chain must not survive'
    assert all(h.startswith('new') for h in db.known_blocks(conn, 'evm:31337', 0).values())


def test_the_rebuilt_chain_keeps_being_indexed_afterwards(conn, monkeypatch):
    """Recovery is not enough if it only happens once."""
    monkeypatch.setattr(config, 'reorg_depth', 5)
    chain = FakeEvm({n: 'old{}'.format(n) for n in range(0, 41)})
    indexer.poll_evm(conn, chain)

    chain.blocks = {n: 'new{}'.format(n) for n in range(0, 5)}
    indexer.poll_evm(conn, chain)

    chain.blocks[5] = 'new5'
    chain.blocks[6] = 'new6'
    indexer.poll_evm(conn, chain)

    assert _evm_cursor(conn)['height'] == 7
    assert db.known_blocks(conn, 'evm:31337', 0)[6] == 'new6'
