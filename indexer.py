#!/usr/bin/env python3
"""The indexer: follows both chains into SQLite.

Run it beside the web app; it is the only writer.  `python3 indexer.py --network devnet`.

It does three things in a loop, per chain:

1. **Check for a reorg.**  The indexer keeps the hash of every block in its rewind
   window: the last `config.reorg_depth` blocks, or down to the chain's finality
   frontier, whichever reaches further back.  Re-read them; at the first one that
   differs, delete every row at or above that height and rewind the cursor to it.

   Two details earn their keep.  The window is kept *below* the frontier as well, so a
   reorg deeper than the chain's declared finality is still caught rather than silently
   believed.  And a hash is recorded for **every** block in the window, not only for
   blocks that held something we wanted: a block with no bridge activity can be replaced
   by one that has some, and without its hash the cursor would already be past it.

   Deleting rather than marking is what makes a restart and a reorg the same thing to
   everything downstream: the index has simply not seen those heights yet.
2. **Scan forward** from the cursor to the tip, writing what it finds.
3. **Save the cursor**, with the frontier and tip it saw.

Each poll's writes and its cursor move are one transaction, so a crash leaves the index
at a height it really scanned.  Every write is an upsert on the natural key -- a deposit
is (txid, out_index), a log is (chain_id, tx_hash, log_index) -- so re-scanning a block
is free and can never double-count.
"""

import argparse
import json
import signal
import sys
import time

import config


log_level = 1


def log(msg, level=1):
    if level <= log_level:
        print('{} {}'.format(time.strftime('%Y-%m-%d %H:%M:%S'), msg), flush=True)


# --- Beldex ----------------------------------------------------------------------------

BELDEX = 'beldex'


def beldex_block_headers(start, end):
    """{height: {'hash', 'timestamp'}} over a contiguous range.

    One call for the whole span: `get_block_headers_range` is a range endpoint, and
    asking per block would turn a page of history into a thousand round trips.
    """
    import beldex_rpc
    if end < start:
        return {}
    out = {}
    reply = beldex_rpc.call('rpc.get_block_headers_range',
                            {'start_height': start, 'end_height': end}, timeout=30)
    for h in reply.get('headers', []):
        out[h['height']] = {'hash': h['hash'], 'timestamp': h.get('timestamp')}
    return out


def beldex_block_hashes(heights):
    """{height: block hash} for the heights given."""
    heights = sorted(set(heights))
    if not heights:
        return {}
    span = beldex_block_headers(heights[0], heights[-1])
    return {h: v['hash'] for h, v in span.items()}


def check_beldex_reorg(conn, from_height):
    """Rewind past any block in the window whose hash has changed.

    Returns the height to resume from, or None when nothing moved.
    """
    import db
    known = db.known_blocks(conn, BELDEX, from_height)
    if not known:
        return None
    current = beldex_block_hashes(known.keys())
    for height in sorted(known):
        now = current.get(height)
        if now is None or now != known[height]:
            log('Beldex reorg at height {}: had {}, chain has {}'.format(
                height, known[height][:16], (now or 'nothing')[:16]))
            db.rollback_beldex(conn, height)
            return height
    return None


def rewind_window(tip, frontier, depth):
    """The lowest height whose hash is still worth keeping.

    `config.reorg_depth` blocks back from the tip, or the finality frontier, whichever
    reaches further.  A chain that reports no frontier at all falls back to the depth
    alone -- it is all there is to go on.
    """
    by_depth = max(0, tip - depth + 1)
    if frontier is None:
        return by_depth
    return max(0, min(frontier, by_depth))


def scan_beldex(conn, gateway, cursor_height, max_blocks, window_from=None):
    """One page of the gateway's history, written to the index.

    Deposits and governance events come straight from `gateway_get_history`.  A
    withdrawal needs a second call: the history says a withdrawal happened but not which
    EVM burn it discharges, and that release ref -- which lives in the transaction's
    extra -- is the only public link between a redeem and its release.
    """
    import beldex_rpc
    import db

    page = beldex_rpc.gateway_get_history(gateway, cursor_height,
                                          max_blocks=max_blocks).get()
    if page is None:
        raise RuntimeError('gateway_get_history failed')

    events = page.get('events', [])
    next_height = page.get('next_height', cursor_height)
    top_height = page.get('top_height', 0)

    # Hashes are needed for two different reasons: every event's own block, and every
    # block in the rewind window whether it held an event or not.  One contiguous
    # headers call covers both, so the span is taken over the union.
    heights = {e['height'] for e in events}
    window = set()
    if window_from is not None:
        window = set(range(max(window_from, cursor_height), next_height))
    wanted = heights | window
    if wanted:
        span = beldex_block_headers(min(wanted), max(wanted))
    else:
        span = {}
    hashes = {h: v['hash'] for h, v in span.items()}
    times = {h: v['timestamp'] for h, v in span.items()}

    # Withdrawal txids first, so their extras are fetched in one call.
    withdrawal_txids = [e['txid'] for e in events if e['type'] == 'withdrawal']
    extras = fetch_tx_extras(withdrawal_txids)

    written = 0
    for e in events:
        height = e['height']
        block_hash = hashes.get(height)
        if block_hash is None:
            # The daemon reported an event in a block whose header it will not serve.
            # Writing it without a hash would make it un-rewindable, so stop the page
            # here and let the next poll retry from this height.
            log('no header for height {}; stopping this page'.format(height))
            next_height = height
            break
        ts = times.get(height)

        if e['type'] == 'deposit':
            db.put_deposit(conn, {
                'txid': e['txid'],
                'out_index': int(e.get('out_index', 0)),
                'height': height,
                'block_hash': block_hash,
                'timestamp': ts,
                'amount': int(e.get('amount', 0)),
                # The memo is encrypted to the gateway's key.  Its presence is public,
                # its contents are not, so only the flag is kept.
                'has_memo': 1 if e.get('enc_memo') else 0,
            })
            written += 1
        elif e['type'] == 'withdrawal':
            ref = extras.get(e['txid'], {}).get('release_ref') or {}
            db.put_withdrawal(conn, {
                'txid': e['txid'],
                'height': height,
                'block_hash': block_hash,
                'timestamp': ts,
                'amount_in': int(e.get('amount', 0)),
                'fee': int(extras.get(e['txid'], {}).get('fee', 0)),
                'ref_chain_id': ref.get('chain_id'),
                # The daemon writes the EVM txid bare; the EVM side writes it 0x-prefixed.
                # Normalise to the EVM spelling here, which is what evm_redeem holds.
                'ref_evm_txid': _evm_txid(ref.get('evm_txid')),
                'ref_log_index': ref.get('log_index'),
            })
            written += 1
        else:
            db.put_gw_event(conn, {
                'height': height, 'txid': e['txid'], 'type': e['type'],
                'block_hash': block_hash, 'timestamp': ts,
            })
            written += 1

        db.record_block(conn, BELDEX, height, block_hash)

    # Blocks in the window that held nothing still need their hash: a reorg can replace
    # an empty block with one that pays the gateway, and the cursor would be past it.
    for height in sorted(window):
        if height < next_height and height in hashes:
            db.record_block(conn, BELDEX, height, hashes[height])

    return next_height, top_height, written


def _evm_txid(txid):
    if not txid:
        return None
    t = str(txid).lower()
    return t if t.startswith('0x') else '0x' + t


def fetch_tx_extras(txids):
    """{txid: {release_ref, fee}} for the transactions given.

    `gateway_release_ref` is a parsed tx_extra field, so this asks for tx_extra and
    reads it out.  A transaction may legally carry several refs; `extract_gateway_
    release_refs` on the daemon side takes them all, but the parsed extra surfaces one,
    which is the one consensus binds the withdrawal to.
    """
    import beldex_rpc
    out = {}
    txids = list(dict.fromkeys(txids))
    for i in range(0, len(txids), 100):
        batch = txids[i:i + 100]
        reply = beldex_rpc.get_transactions(batch).get()
        if reply is None:
            raise RuntimeError('get_transactions failed')
        for tx in reply.get('txs', []):
            extra = tx.get('extra') or {}
            out[tx['tx_hash']] = {
                'release_ref': extra.get('gateway_release_ref'),
                'fee': tx.get('fee', 0),
            }
    return out


def poll_beldex(conn, gateway):
    import beldex_rpc
    import db
    import matching

    info = beldex_rpc.get_info(cache_seconds=0).get()
    if info is None:
        raise RuntimeError('get_info failed')
    tip = int(info.get('height', 0)) - 1
    frontier, _ = matching.beldex_frontier(info, config.beldex_fallback_confirmations)

    cursor = db.get_cursor(conn, BELDEX, default=0)
    start = cursor['height']

    window_from = rewind_window(tip, frontier, config.reorg_depth)

    conn.execute('BEGIN')
    try:
        rewind = check_beldex_reorg(conn, window_from)
        if rewind is not None:
            start = min(start, rewind)

        next_height, top, written = scan_beldex(
            conn, gateway, start, config.beldex_scan_blocks, window_from=window_from)

        # Below the window nothing is re-checked again, so its hashes are dead weight.
        db.forget_blocks_below(conn, BELDEX, window_from - 1)
        db.set_cursor(conn, BELDEX, next_height,
                      frontier if frontier is not None else 0, top or tip, int(time.time()))
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise

    if written or next_height != start:
        log('beldex: {} -> {} (tip {}, frontier {}), {} rows'.format(
            start, next_height, tip, frontier, written), level=2)
    return next_height < (top or tip)       # more to scan right now


# --- EVM -------------------------------------------------------------------------------

def check_evm_reorg(conn, chain, from_block):
    import db
    source = 'evm:{}'.format(chain.chain_id)
    known = db.known_blocks(conn, source, from_block)
    for number in sorted(known):
        try:
            now = chain.block_hash(number)
        except Exception:               # noqa: BLE001 -- the block is gone: reorged away
            now = None
        if now is not None and _same_hash(now, known[number]):
            continue
        log('{} reorg at block {}: had {}, chain has {}'.format(
            chain.name, number, known[number][:16], (now or 'nothing')[:16]))
        db.rollback_evm(conn, chain.chain_id, number)
        return number
    return None


def _same_hash(a, b):
    a = a if a.startswith('0x') else '0x' + a
    b = b if b.startswith('0x') else '0x' + b
    return a.lower() == b.lower()


def scan_evm(conn, chain, from_block, to_block, window_from=None):
    import db
    import evm

    logs = chain.logs(from_block, to_block)
    times = chain.block_timestamps(e['block_number'] for e in logs)

    written = 0
    for entry in logs:
        ts = times.get(entry['block_number'])
        name = entry['name']
        if name == evm.MINT_EVENT:
            db.put_mint(conn, evm.mint_row(chain.chain_id, entry, ts))
            written += 1
        elif name == evm.REDEEM_EVENT:
            db.put_redeem(conn, evm.redeem_row(chain.chain_id, entry, ts))
            written += 1
        if name in evm.GOVERNANCE_EVENTS:
            db.put_event(conn, evm.event_row(chain.chain_id, entry, ts))
            written += 1
        db.record_block(conn, 'evm:{}'.format(chain.chain_id),
                        entry['block_number'], entry['block_hash'])

    # Every block in the rewind window gets its hash recorded, log or no log: a reorg
    # can replace an empty block with one carrying a mint, and without its hash the
    # cursor is already past it and that mint is lost for good.  Blocks below the window
    # are skipped, so catching up from a deploy block stays one call per range.
    lo = from_block if window_from is None else max(from_block, window_from)
    for number in range(lo, to_block + 1):
        try:
            db.record_block(conn, 'evm:{}'.format(chain.chain_id), number,
                            chain.block_hash(number))
        except Exception:               # noqa: BLE001 -- the tip moved under us
            break
    return written


def poll_evm(conn, chain):
    import db

    source = 'evm:{}'.format(chain.chain_id)
    tip = chain.tip()
    frontier = chain.frontier()

    cursor = db.get_cursor(conn, source, default=chain.deploy_block)
    start = max(cursor['height'], chain.deploy_block)
    window_from = max(chain.deploy_block,
                      rewind_window(tip, frontier, config.reorg_depth))

    conn.execute('BEGIN')
    try:
        # A chain does not shrink.  A tip below the cursor means the chain id we are
        # asking is no longer answering for the chain we indexed -- a devnet rebuilt
        # from genesis, an RPC re-pointed at another node, a node restored behind
        # where it was.  Every row above that tip describes a block this chain does
        # not have, and leaving the cursor above the tip would freeze this chain's
        # index for good: each later poll would fall straight through the `start >
        # tip` return below and scan nothing, with no page saying so.  Drop what is
        # above the tip and read the chain again from the deploy block.  That rescan
        # is bounded by the tip itself, which is by definition shorter than what we
        # had already read, and the writes are keyed, so re-reading costs little and
        # changes nothing that was right.
        if start > tip + 1:
            log('{}: tip {} is below the cursor at {}; this is not the chain that was '
                'indexed. Dropping everything above the tip and re-reading from block '
                '{}'.format(chain.name, tip, start, chain.deploy_block))
            db.rollback_evm(conn, chain.chain_id, tip + 1)
            start = chain.deploy_block

        rewind = check_evm_reorg(conn, chain, window_from)
        if rewind is not None:
            start = min(start, rewind)

        if start > tip:
            db.set_cursor(conn, source, start, frontier, tip, int(time.time()))
            conn.execute('COMMIT')
            return False

        end = min(tip, start + config.evm_scan_blocks - 1)
        written = scan_evm(conn, chain, start, end, window_from=window_from)
        db.forget_blocks_below(conn, source, window_from - 1)
        db.set_cursor(conn, source, end + 1, frontier, tip, int(time.time()))
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise

    if written or end >= start:
        log('{}: {} -> {} (tip {}), {} rows'.format(
            chain.name, start, end, tip, written), level=2)
    return end < tip


# --- reserves snapshots ------------------------------------------------------------------

def snapshot_reserves(conn, gateway, chains):
    """Record BDX locked against wBDX supply, for the reserves chart.

    Not derivable later: `totalSupply()` only answers for the chain's current state, so
    a history has to be sampled as it happens.
    """
    import beldex_rpc
    import db

    reserves = beldex_rpc.bridge_get_reserves(gateway, cache_seconds=0).get()
    if reserves is None:
        return
    supply = {}
    for chain in chains:
        try:
            supply[str(chain.chain_id)] = int(
                chain.contract.functions.totalSupply().call())
        except Exception as e:          # noqa: BLE001
            log('{}: totalSupply failed: {}'.format(chain.name, e))
            return                      # a partial sum would read as a reserve shortfall
    info = beldex_rpc.get_info(cache_seconds=0).get() or {}
    conn.execute('BEGIN')
    try:
        db.put_reserve_snapshot(conn, int(time.time()), int(info.get('height', 0)) - 1,
                                int(reserves.get('gateway_balance', 0)), supply)
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise


# --- the loop ----------------------------------------------------------------------------

_stop = False


def _handle_stop(signum, frame):        # noqa: ARG001
    global _stop
    _stop = True
    log('stopping')


def resolve_gateway():
    """The bridge gateway's address: from config, or discovered on the chain."""
    import beldex_rpc
    if config.gateway:
        return config.gateway
    address, count = beldex_rpc.find_bridge_gateway()
    if address is None:
        raise SystemExit(
            'no gateway carries the bridge_reserve flag on this chain, and config.gateway '
            'is not set. Set it in your network file once the bridge gateway exists.')
    if count > 1:
        log('warning: {} gateways carry the bridge_reserve flag; using {}. '
            'Set config.gateway to name one explicitly.'.format(count, address))
    log('discovered bridge gateway {}'.format(address))
    return address


def main(argv=None):
    global log_level

    p = argparse.ArgumentParser(description='Index the Beldex bridge into SQLite.')
    p.add_argument('--network', choices=('mainnet', 'testnet', 'devnet'),
                   help='load that network\'s config module')
    p.add_argument('--once', action='store_true',
                   help='catch up to both tips and exit, instead of following')
    p.add_argument('--database', help='override config.database')
    p.add_argument('--gateway', help='override config.gateway')
    p.add_argument('-v', '--verbose', action='count', default=0)
    args = p.parse_args(argv)

    log_level = 1 + args.verbose

    # networks/ holds settings only, with no Flask dependency, so the indexer never
    # drags the web app in.  config.load applies local_config.py on top of it.
    config.load(args.network)

    if args.database:
        config.database = args.database
    if args.gateway:
        config.gateway = args.gateway

    import db
    import evm

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    conn = db.init(db.connect(config.database))
    gateway = resolve_gateway()
    chains = [evm.Chain(c) for c in config.evm_chains]
    if not chains:
        log('warning: no EVM chains configured; only the Beldex side will be indexed')

    log('indexing gateway {} and {} EVM chain(s) into {}'.format(
        gateway, len(chains), config.database))

    last_snapshot = 0
    while not _stop:
        more = False
        try:
            more |= poll_beldex(conn, gateway)
        except Exception as e:          # noqa: BLE001 -- a poll failure must not stop us
            log('beldex poll failed: {}'.format(e))

        for chain in chains:
            if _stop:
                break
            try:
                more |= poll_evm(conn, chain)
            except Exception as e:      # noqa: BLE001
                log('{} poll failed: {}'.format(chain.name, e))
                chain.drop_connection()

        now = time.time()
        if now - last_snapshot >= config.reserve_snapshot_interval:
            try:
                snapshot_reserves(conn, gateway, chains)
                last_snapshot = now
            except Exception as e:      # noqa: BLE001
                log('reserve snapshot failed: {}'.format(e))

        if args.once and not more:
            break
        if not more:
            for _ in range(int(config.poll_interval * 10)):
                if _stop:
                    break
                time.sleep(0.1)

    conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
