"""The index: SQLite schema, writes for the indexer, reads for the web app.

Two rules shape this file.

**Nothing derived is stored.**  A deposit row says what the Beldex chain says; a mint
row says what the contract emitted.  Whether a deposit *was* minted is a join, computed
when a page asks.  Re-indexing a chain can therefore never leave a stale link behind,
and a row that arrives out of order needs no fixing up.

**Every row carries the hash of the block it came from.**  That is what makes a reorg
recoverable: on each poll the indexer re-reads the blocks above the chain's finality
frontier and compares hashes, and where one differs it deletes at or above that height
and rewinds.  Without the hash it could only guess.
"""

import json
import os
import sqlite3
import threading

SCHEMA_VERSION = 1

SCHEMA = """
-- One row per chain we follow: 'beldex', or 'evm:<chain_id>'.
CREATE TABLE IF NOT EXISTS cursor (
    source      TEXT PRIMARY KEY,
    height      INTEGER NOT NULL,   -- next height/block to scan
    frontier    INTEGER NOT NULL DEFAULT 0,  -- finality frontier at the last poll
    tip         INTEGER NOT NULL DEFAULT 0,  -- chain tip at the last poll
    updated_at  INTEGER NOT NULL DEFAULT 0
);

-- Block hashes above the frontier, so a reorg can be spotted and unwound.  Rows at or
-- below the frontier are dropped: they cannot change, so keeping them buys nothing.
CREATE TABLE IF NOT EXISTS block (
    source      TEXT NOT NULL,
    height      INTEGER NOT NULL,
    hash        TEXT NOT NULL,
    PRIMARY KEY (source, height)
);

-- A payment INTO the bridge gateway.  The unit is the output, not the transaction: one
-- Beldex tx may pay the gateway several times and each is its own deposit, which is why
-- the contract's replay key is (beldexTxid, outputIndex) too.
CREATE TABLE IF NOT EXISTS bdx_deposit (
    txid        TEXT NOT NULL,
    out_index   INTEGER NOT NULL,
    height      INTEGER NOT NULL,
    block_hash  TEXT NOT NULL,
    timestamp   INTEGER,
    amount      INTEGER NOT NULL,       -- atomic BDX (1 BDX = 1e9)
    -- The routing memo is encrypted to the gateway's key.  A public explorer cannot
    -- read it, so only its presence is recorded; the destination becomes public when
    -- the mint lands.
    has_memo    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (txid, out_index)
);
CREATE INDEX IF NOT EXISTS bdx_deposit_height ON bdx_deposit(height DESC);

-- A payment OUT of the gateway.  For a bridge reserve gateway every one of these must
-- name the EVM burn it discharges (`gateway_release_ref`), which is the only public
-- link between a redeem and its release.
CREATE TABLE IF NOT EXISTS bdx_withdrawal (
    txid           TEXT PRIMARY KEY,
    height         INTEGER NOT NULL,
    block_hash     TEXT NOT NULL,
    timestamp      INTEGER,
    amount_in      INTEGER NOT NULL,    -- total spent from the gateway balance
    fee            INTEGER NOT NULL DEFAULT 0,
    ref_chain_id   INTEGER,             -- NULL when the tx carries no release ref
    ref_evm_txid   TEXT,
    ref_log_index  INTEGER
);
CREATE INDEX IF NOT EXISTS bdx_withdrawal_height ON bdx_withdrawal(height DESC);
CREATE INDEX IF NOT EXISTS bdx_withdrawal_ref
    ON bdx_withdrawal(ref_chain_id, ref_evm_txid, ref_log_index);

-- Everything else the gateway's history reports: register, update, freeze, unfreeze,
-- repoint.  These are governance, and belong on the events page beside the contract's.
CREATE TABLE IF NOT EXISTS bdx_gw_event (
    height      INTEGER NOT NULL,
    txid        TEXT NOT NULL,
    type        TEXT NOT NULL,
    block_hash  TEXT NOT NULL,
    timestamp   INTEGER,
    PRIMARY KEY (height, txid, type)
);
CREATE INDEX IF NOT EXISTS bdx_gw_event_height ON bdx_gw_event(height DESC);

-- Minted(to, amount, beldexTxid, outputIndex): the deposit side landing on an EVM chain.
CREATE TABLE IF NOT EXISTS evm_mint (
    chain_id      INTEGER NOT NULL,
    tx_hash       TEXT NOT NULL,
    log_index     INTEGER NOT NULL,
    block_number  INTEGER NOT NULL,
    block_hash    TEXT NOT NULL,
    timestamp     INTEGER,
    to_addr       TEXT NOT NULL,        -- lowercase 0x…
    amount        INTEGER NOT NULL,
    beldex_txid   TEXT NOT NULL,        -- lowercase hex, no 0x: matches bdx_deposit.txid
    output_index  INTEGER NOT NULL,
    PRIMARY KEY (chain_id, tx_hash, log_index)
);
CREATE INDEX IF NOT EXISTS evm_mint_deposit ON evm_mint(beldex_txid, output_index);
CREATE INDEX IF NOT EXISTS evm_mint_to ON evm_mint(to_addr, block_number DESC);
CREATE INDEX IF NOT EXISTS evm_mint_block ON evm_mint(chain_id, block_number DESC);

-- RedeemToNative(from, amount, beldexAddress): wBDX burnt, asking for native BDX.
-- The Beldex address here is plaintext -- the only place it is public, since the
-- release that pays it spends to one-time output keys.
CREATE TABLE IF NOT EXISTS evm_redeem (
    chain_id      INTEGER NOT NULL,
    tx_hash       TEXT NOT NULL,
    log_index     INTEGER NOT NULL,
    block_number  INTEGER NOT NULL,
    block_hash    TEXT NOT NULL,
    timestamp     INTEGER,
    from_addr     TEXT NOT NULL,
    amount        INTEGER NOT NULL,
    beldex_addr   TEXT NOT NULL,
    PRIMARY KEY (chain_id, tx_hash, log_index)
);
CREATE INDEX IF NOT EXISTS evm_redeem_from ON evm_redeem(from_addr, block_number DESC);
CREATE INDEX IF NOT EXISTS evm_redeem_addr ON evm_redeem(beldex_addr, block_number DESC);
CREATE INDEX IF NOT EXISTS evm_redeem_block ON evm_redeem(chain_id, block_number DESC);

-- Every other contract event: rotations, takeovers, pauses, cap and fee changes, admin
-- and guardian changes.  Arguments are kept as JSON rather than one column per event,
-- because the set of events is the contract's business and will grow.
CREATE TABLE IF NOT EXISTS evm_event (
    chain_id      INTEGER NOT NULL,
    tx_hash       TEXT NOT NULL,
    log_index     INTEGER NOT NULL,
    block_number  INTEGER NOT NULL,
    block_hash    TEXT NOT NULL,
    timestamp     INTEGER,
    name          TEXT NOT NULL,
    args          TEXT NOT NULL,        -- JSON object
    PRIMARY KEY (chain_id, tx_hash, log_index)
);
CREATE INDEX IF NOT EXISTS evm_event_block ON evm_event(block_number DESC);
CREATE INDEX IF NOT EXISTS evm_event_name ON evm_event(name, block_number DESC);

-- Periodic proof-of-reserves samples, for the history chart.  Not derivable after the
-- fact: totalSupply() is only readable at the chain's current state.
CREATE TABLE IF NOT EXISTS reserve_snapshot (
    timestamp   INTEGER PRIMARY KEY,
    height      INTEGER NOT NULL,
    gateway_balance INTEGER NOT NULL,
    supply      TEXT NOT NULL           -- JSON {chain_id: totalSupply}
);
"""


def _drop_orphaned_wal(path):
    """Remove a -wal/-shm pair whose database is gone.

    Re-indexing is "delete the file and start again", and the obvious way to do that --
    `rm devnet.sqlite3` -- leaves the two WAL sidecars behind.  Usually SQLite copes.  A
    pair left by a process that died partway through creating the database does not: the
    open then fails with `disk I/O error`, which sends you to look at the disk rather
    than at the two stray files, and no amount of retrying clears it.

    A WAL without its database holds nothing recoverable, so dropping it is always safe,
    and it costs one stat when the database is present -- in which case both files are
    left strictly alone, because then they are live state.
    """
    if os.path.exists(path):
        return
    for suffix in ('-wal', '-shm'):
        stray = path + suffix
        if os.path.exists(stray):
            try:
                os.remove(stray)
            except OSError:         # not ours to remove; sqlite will say so in a moment
                pass


class NoIndex(Exception):
    """The index file does not exist: the indexer has not written it yet."""

    def __init__(self, path):
        super().__init__('no index at {}: has the indexer run?'.format(path))
        self.path = path


def connect(path, *, readonly=False):
    """Open the index.

    The web app opens it read-only, so a bug in a page can never corrupt the index the
    indexer is writing.  WAL lets both run at once.
    """
    if readonly:
        conn = sqlite3.connect('file:{}?mode=ro'.format(path), uri=True,
                               check_same_thread=False)
    else:
        _drop_orphaned_wal(path)
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout = 5000')
    if not readonly:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('PRAGMA synchronous = NORMAL')
        conn.execute('PRAGMA foreign_keys = ON')
    return conn


def init(conn):
    """Create the tables if they are not there, and check the schema version.

    There is no migration machinery on purpose: the index is a cache of two public
    chains, so a schema change is answered by re-indexing from the deploy block, which
    costs minutes.  A version mismatch is refused rather than guessed at.
    """
    conn.executescript(SCHEMA)
    have = conn.execute('PRAGMA user_version').fetchone()[0]
    if have == 0:
        conn.execute('PRAGMA user_version = {}'.format(SCHEMA_VERSION))
    elif have != SCHEMA_VERSION:
        raise RuntimeError(
            'index was built by schema version {}, this is version {}; '
            'delete the database file and re-index'.format(have, SCHEMA_VERSION))
    return conn


# --- cursors and reorg handling --------------------------------------------------------

def get_cursor(conn, source, default=0):
    row = conn.execute('SELECT * FROM cursor WHERE source = ?', (source,)).fetchone()
    return row if row else {'source': source, 'height': default, 'frontier': 0,
                            'tip': 0, 'updated_at': 0}


def set_cursor(conn, source, height, frontier, tip, now):
    conn.execute(
        'INSERT INTO cursor (source, height, frontier, tip, updated_at) '
        'VALUES (?, ?, ?, ?, ?) ON CONFLICT(source) DO UPDATE SET '
        'height = excluded.height, frontier = excluded.frontier, '
        'tip = excluded.tip, updated_at = excluded.updated_at',
        (source, height, frontier, tip, now))


def record_block(conn, source, height, block_hash):
    conn.execute('INSERT INTO block (source, height, hash) VALUES (?, ?, ?) '
                 'ON CONFLICT(source, height) DO UPDATE SET hash = excluded.hash',
                 (source, height, block_hash))


def known_blocks(conn, source, from_height):
    """{height: hash} for the blocks we still hold hashes for, at or above a height."""
    return {r['height']: r['hash'] for r in conn.execute(
        'SELECT height, hash FROM block WHERE source = ? AND height >= ? ORDER BY height',
        (source, from_height))}


def forget_blocks_below(conn, source, height):
    """Drop hashes at or below the finality frontier: they can no longer change."""
    conn.execute('DELETE FROM block WHERE source = ? AND height <= ?', (source, height))


# Which tables a rollback has to clear, per source, and the column holding the height.
_BELDEX_TABLES = (('bdx_deposit', 'height'), ('bdx_withdrawal', 'height'),
                  ('bdx_gw_event', 'height'))
_EVM_TABLES = (('evm_mint', 'block_number'), ('evm_redeem', 'block_number'),
               ('evm_event', 'block_number'))


def rollback_beldex(conn, height):
    """Undo everything the Beldex chain told us at or above `height`.

    Called when a block hash we recorded no longer matches the chain: that block and
    everything after it was never really there.  Deleting rather than marking keeps the
    "nothing derived is stored" rule honest -- after a rollback the index simply has not
    seen those heights yet, and the next scan re-reads them.
    """
    for table, col in _BELDEX_TABLES:
        conn.execute('DELETE FROM {} WHERE {} >= ?'.format(table, col), (height,))
    conn.execute('DELETE FROM block WHERE source = ? AND height >= ?', ('beldex', height))


def rollback_evm(conn, chain_id, block_number):
    """The same, for one EVM chain."""
    for table, col in _EVM_TABLES:
        conn.execute('DELETE FROM {} WHERE chain_id = ? AND {} >= ?'.format(table, col),
                     (chain_id, block_number))
    conn.execute('DELETE FROM block WHERE source = ? AND height >= ?',
                 ('evm:{}'.format(chain_id), block_number))


# --- writes ----------------------------------------------------------------------------

def put_deposit(conn, d):
    conn.execute(
        'INSERT INTO bdx_deposit (txid, out_index, height, block_hash, timestamp, '
        'amount, has_memo) VALUES (:txid, :out_index, :height, :block_hash, :timestamp, '
        ':amount, :has_memo) ON CONFLICT(txid, out_index) DO UPDATE SET '
        'height = excluded.height, block_hash = excluded.block_hash, '
        'timestamp = excluded.timestamp, amount = excluded.amount, '
        'has_memo = excluded.has_memo', d)


def put_withdrawal(conn, w):
    conn.execute(
        'INSERT INTO bdx_withdrawal (txid, height, block_hash, timestamp, amount_in, '
        'fee, ref_chain_id, ref_evm_txid, ref_log_index) VALUES (:txid, :height, '
        ':block_hash, :timestamp, :amount_in, :fee, :ref_chain_id, :ref_evm_txid, '
        ':ref_log_index) ON CONFLICT(txid) DO UPDATE SET height = excluded.height, '
        'block_hash = excluded.block_hash, timestamp = excluded.timestamp, '
        'amount_in = excluded.amount_in, fee = excluded.fee, '
        'ref_chain_id = excluded.ref_chain_id, ref_evm_txid = excluded.ref_evm_txid, '
        'ref_log_index = excluded.ref_log_index', w)


def put_gw_event(conn, e):
    conn.execute(
        'INSERT INTO bdx_gw_event (height, txid, type, block_hash, timestamp) '
        'VALUES (:height, :txid, :type, :block_hash, :timestamp) '
        'ON CONFLICT(height, txid, type) DO UPDATE SET '
        'block_hash = excluded.block_hash, timestamp = excluded.timestamp', e)


def put_mint(conn, m):
    conn.execute(
        'INSERT INTO evm_mint (chain_id, tx_hash, log_index, block_number, block_hash, '
        'timestamp, to_addr, amount, beldex_txid, output_index) VALUES (:chain_id, '
        ':tx_hash, :log_index, :block_number, :block_hash, :timestamp, :to_addr, '
        ':amount, :beldex_txid, :output_index) '
        'ON CONFLICT(chain_id, tx_hash, log_index) DO UPDATE SET '
        'block_number = excluded.block_number, block_hash = excluded.block_hash, '
        'timestamp = excluded.timestamp', m)


def put_redeem(conn, r):
    conn.execute(
        'INSERT INTO evm_redeem (chain_id, tx_hash, log_index, block_number, block_hash, '
        'timestamp, from_addr, amount, beldex_addr) VALUES (:chain_id, :tx_hash, '
        ':log_index, :block_number, :block_hash, :timestamp, :from_addr, :amount, '
        ':beldex_addr) ON CONFLICT(chain_id, tx_hash, log_index) DO UPDATE SET '
        'block_number = excluded.block_number, block_hash = excluded.block_hash, '
        'timestamp = excluded.timestamp', r)


def put_event(conn, e):
    conn.execute(
        'INSERT INTO evm_event (chain_id, tx_hash, log_index, block_number, block_hash, '
        'timestamp, name, args) VALUES (:chain_id, :tx_hash, :log_index, :block_number, '
        ':block_hash, :timestamp, :name, :args) '
        'ON CONFLICT(chain_id, tx_hash, log_index) DO UPDATE SET '
        'block_number = excluded.block_number, block_hash = excluded.block_hash, '
        'timestamp = excluded.timestamp', e)


def put_reserve_snapshot(conn, timestamp, height, gateway_balance, supply):
    conn.execute(
        'INSERT INTO reserve_snapshot (timestamp, height, gateway_balance, supply) '
        'VALUES (?, ?, ?, ?) ON CONFLICT(timestamp) DO NOTHING',
        (timestamp, height, gateway_balance, json.dumps(supply)))


def last_reserve_snapshot(conn):
    return conn.execute(
        'SELECT * FROM reserve_snapshot ORDER BY timestamp DESC LIMIT 1').fetchone()


def reserve_snapshots(conn, limit=500):
    rows = conn.execute('SELECT * FROM reserve_snapshot ORDER BY timestamp DESC LIMIT ?',
                        (limit,)).fetchall()
    return list(reversed(rows))


# --- reads: the joins the pages are built from -----------------------------------------
#
# A deposit's mint and a redeem's release are LEFT JOINs, never stored columns.  The
# join keys are exactly the ones the two chains agreed on: the contract's replay key
# (beldexTxid, outputIndex) in one direction, and the withdrawal's release ref
# (chain_id, evm_txid, log_index) in the other.

_DEPOSIT_SELECT = """
SELECT d.txid, d.out_index, d.height, d.block_hash, d.timestamp, d.amount, d.has_memo,
       m.chain_id   AS mint_chain_id,
       m.tx_hash    AS mint_tx_hash,
       m.log_index  AS mint_log_index,
       m.block_number AS mint_block,
       m.timestamp  AS mint_timestamp,
       m.to_addr    AS mint_to,
       m.amount     AS mint_amount
FROM bdx_deposit d
LEFT JOIN evm_mint m ON m.beldex_txid = d.txid AND m.output_index = d.out_index
"""

_REDEEM_SELECT = """
SELECT r.chain_id, r.tx_hash, r.log_index, r.block_number, r.block_hash, r.timestamp,
       r.from_addr, r.amount, r.beldex_addr,
       w.txid      AS release_txid,
       w.height    AS release_height,
       w.timestamp AS release_timestamp,
       w.amount_in AS release_amount_in,
       w.fee       AS release_fee
FROM evm_redeem r
LEFT JOIN bdx_withdrawal w ON w.ref_chain_id = r.chain_id
                          AND w.ref_evm_txid = r.tx_hash
                          AND w.ref_log_index = r.log_index
"""


def recent_deposits(conn, limit=20, offset=0):
    return conn.execute(_DEPOSIT_SELECT + ' ORDER BY d.height DESC, d.txid, d.out_index '
                        'LIMIT ? OFFSET ?', (limit, offset)).fetchall()


def recent_redeems(conn, limit=20, offset=0):
    return conn.execute(_REDEEM_SELECT + ' ORDER BY r.block_number DESC, r.log_index '
                        'LIMIT ? OFFSET ?', (limit, offset)).fetchall()


def deposit(conn, txid, out_index=None):
    """One deposit, or every gateway output of a transaction when out_index is None."""
    if out_index is None:
        return conn.execute(_DEPOSIT_SELECT + ' WHERE d.txid = ? ORDER BY d.out_index',
                            (txid,)).fetchall()
    return conn.execute(_DEPOSIT_SELECT + ' WHERE d.txid = ? AND d.out_index = ?',
                        (txid, out_index)).fetchall()


def redeem(conn, tx_hash, log_index=None, chain_id=None):
    """One redeem, or every redeem in a transaction when log_index is None."""
    where, args = ' WHERE r.tx_hash = ?', [tx_hash]
    if log_index is not None:
        where += ' AND r.log_index = ?'
        args.append(log_index)
    if chain_id is not None:
        where += ' AND r.chain_id = ?'
        args.append(chain_id)
    return conn.execute(_REDEEM_SELECT + where + ' ORDER BY r.log_index', args).fetchall()


def mints_in_tx(conn, tx_hash):
    """Every Minted event in an EVM transaction, with the deposit each one discharges.

    Anchored on the deposit table, so a mint whose Beldex deposit has not been indexed
    yet does not appear here.  Use `mints_by_tx` for the EVM side on its own.
    """
    return conn.execute(
        _DEPOSIT_SELECT + ' WHERE m.tx_hash = ? ORDER BY m.log_index',
        (tx_hash,)).fetchall()


# The mint tables read from the EVM side alone.  The joins above start from the Beldex
# deposit, which is right for "where is my transfer" -- but it hides a mint whose deposit
# the indexer has not reached yet, and that is exactly the case where a user holding
# their mint hash most wants an answer.  These two let a page show what one chain proves
# without waiting for the other.

def mints_by_tx(conn, tx_hash):
    return conn.execute(
        'SELECT * FROM evm_mint WHERE tx_hash = ? ORDER BY log_index',
        (tx_hash,)).fetchall()


def mints_for_deposit(conn, beldex_txid, out_index=None):
    sql = 'SELECT * FROM evm_mint WHERE beldex_txid = ?'
    args = [beldex_txid]
    if out_index is not None:
        sql += ' AND output_index = ?'
        args.append(out_index)
    return conn.execute(sql + ' ORDER BY output_index', args).fetchall()


def mint_as_transfer(m):
    """An evm_mint row in the shape the deposit pages expect.

    The deposit's own columns are left None: the Beldex side is not indexed, and filling
    them in from the mint would be the explorer asserting something no chain told it.
    """
    return {
        'txid': m['beldex_txid'], 'out_index': m['output_index'],
        'height': None, 'block_hash': None, 'timestamp': None,
        'amount': None, 'has_memo': None,
        'mint_chain_id': m['chain_id'], 'mint_tx_hash': m['tx_hash'],
        'mint_log_index': m['log_index'], 'mint_block': m['block_number'],
        'mint_timestamp': m['timestamp'], 'mint_to': m['to_addr'],
        'mint_amount': m['amount'],
    }


def release_by_txid(conn, txid):
    """A gateway withdrawal and the redeem it discharges, by its Beldex txid."""
    return conn.execute(
        _REDEEM_SELECT + ' WHERE w.txid = ? ORDER BY r.log_index', (txid,)).fetchall()


def releases_by_ref(conn, tx_hash, log_index=None, chain_id=None):
    """Gateway withdrawals that name this EVM burn, straight off `gateway_release_ref`.

    `release_by_txid` reads the joined view, so it answers only once the burn itself has
    been indexed.  This one asks the Beldex side alone: beldexd records the ref in the
    release's tx_extra, so the explorer can still say "you were paid, in this release"
    while the EVM chain is unreachable, lagging, or simply not configured.
    """
    sql = 'SELECT * FROM bdx_withdrawal WHERE ref_evm_txid = ?'
    args = [tx_hash]
    if log_index is not None:
        sql += ' AND ref_log_index = ?'
        args.append(log_index)
    if chain_id is not None:
        sql += ' AND ref_chain_id = ?'
        args.append(chain_id)
    return conn.execute(sql + ' ORDER BY ref_log_index', args).fetchall()


def unmatched_release_count(conn):
    """Releases indexed whose EVM burn is not, so they appear in no redeem table."""
    return conn.execute(
        'SELECT COUNT(*) FROM bdx_withdrawal w WHERE w.ref_evm_txid IS NOT NULL AND NOT '
        'EXISTS (SELECT 1 FROM evm_redeem r WHERE r.chain_id = w.ref_chain_id '
        'AND r.tx_hash = w.ref_evm_txid AND r.log_index = w.ref_log_index)').fetchone()[0]


def stale_deposit_count(conn, cutoff_ts, frontier):
    """Confirmed bridge deposits that have gone unminted past `cutoff_ts`.

    The counterpart of matching.is_mint_stale, as a count over the whole index rather
    than over one page of it, so the home page can say how many need a look.  Same two
    exclusions: a deposit with no memo was never a bridge transfer, and a deposit the
    Beldex chain has not finalised yet is not late, it is young.

    Returns 0 when the chain reports no finality frontier: without one, nothing here is
    confirmed, so nothing here is overdue.
    """
    if frontier is None:
        return 0
    return conn.execute(
        'SELECT COUNT(*) FROM bdx_deposit d WHERE d.has_memo = 1 AND d.height <= ? '
        'AND d.timestamp IS NOT NULL AND d.timestamp <= ? AND NOT EXISTS ('
        'SELECT 1 FROM evm_mint m WHERE m.beldex_txid = d.txid '
        'AND m.output_index = d.out_index)', (frontier, cutoff_ts)).fetchone()[0]


def withdrawal(conn, txid):
    return conn.execute('SELECT * FROM bdx_withdrawal WHERE txid = ?', (txid,)).fetchone()


def mints_to(conn, address, limit=100, offset=0):
    return conn.execute(
        _DEPOSIT_SELECT + ' WHERE m.to_addr = ? ORDER BY m.block_number DESC, m.log_index '
        'LIMIT ? OFFSET ?', (address.lower(), limit, offset)).fetchall()


def redeems_from(conn, address, limit=100, offset=0):
    return conn.execute(
        _REDEEM_SELECT + ' WHERE r.from_addr = ? ORDER BY r.block_number DESC, r.log_index '
        'LIMIT ? OFFSET ?', (address.lower(), limit, offset)).fetchall()


def redeems_to_beldex(conn, beldex_addr, limit=100, offset=0):
    return conn.execute(
        _REDEEM_SELECT + ' WHERE r.beldex_addr = ? ORDER BY r.block_number DESC, '
        'r.log_index LIMIT ? OFFSET ?', (beldex_addr, limit, offset)).fetchall()


def contract_events(conn, limit=100, offset=0, name=None):
    where, args = '', []
    if name:
        where = ' WHERE name = ?'
        args.append(name)
    args += [limit, offset]
    rows = conn.execute(
        'SELECT * FROM evm_event' + where +
        ' ORDER BY block_number DESC, log_index DESC LIMIT ? OFFSET ?', args).fetchall()
    out = []
    for r in rows:
        e = {k: r[k] for k in r.keys()}
        e['args'] = json.loads(e['args'])
        out.append(e)
    return out


def gateway_events(conn, limit=100, offset=0):
    return conn.execute(
        'SELECT * FROM bdx_gw_event ORDER BY height DESC LIMIT ? OFFSET ?',
        (limit, offset)).fetchall()


def counts(conn):
    """How much the index holds, for the footer and /api/status."""
    out = {}
    for name, sql in (
            ('deposits', 'SELECT COUNT(*) FROM bdx_deposit'),
            ('withdrawals', 'SELECT COUNT(*) FROM bdx_withdrawal'),
            ('mints', 'SELECT COUNT(*) FROM evm_mint'),
            ('redeems', 'SELECT COUNT(*) FROM evm_redeem'),
            ('events', 'SELECT COUNT(*) FROM evm_event')):
        out[name] = conn.execute(sql).fetchone()[0]
    return out


def all_cursors(conn):
    return conn.execute('SELECT * FROM cursor ORDER BY source').fetchall()


# --- a read-only handle per thread for the web app -------------------------------------

_local = threading.local()


def readonly(path):
    """A read-only connection for this thread, opened once and kept.

    Flask serves each request on a worker thread and sqlite3 connections are not safe
    to share across them, so each gets its own.
    """
    conn = getattr(_local, 'conn', None)
    if conn is None or getattr(_local, 'path', None) != path:
        if not os.path.exists(path):
            # The indexer has not run yet.  On a fresh deployment the web app is
            # normally up first, so this is an ordinary state, not a failure: say so in
            # a word the pages can act on rather than letting sqlite's "unable to open
            # database file" turn every page into a 500.
            raise NoIndex(path)
        conn = connect(path, readonly=True)
        _local.conn = conn
        _local.path = path
    return conn
