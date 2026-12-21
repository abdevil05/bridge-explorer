#!/usr/bin/env python3
"""The Beldex bridge explorer: a public view of BDX ↔ wBDX transfers.

Sister site to the Beldex blockchain explorer, and built the same way: Flask, Jinja2
templates, one stylesheet, no JS framework.  It differs in one way that matters.  The
blockchain explorer is stateless, because every page it draws is one beldexd call away.
A transfer is not: joining a Beldex deposit to the mint it caused means holding history
from two chains at once, so this one reads an index that `indexer.py` keeps.  Anything
that can be read live -- caps, the committee, whether the contract is paused -- still is,
so a page never shows a stale answer where a fresh one was available.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from io import BytesIO

import flask
import qrcode
from werkzeug.routing import BaseConverter

import beldex_rpc
import config
import db
import evm
import fmt
import matching

# Configuration is NOT loaded here.  It belongs to whichever entry point started us,
# because it has to happen in one order -- the network module first, local_config.py
# last -- and only the entry point knows which network this is.  Loading at import time
# instead meant local_config ran with no network applied, so the documented
# `config.evm_chains[0][...] = ...` indexed an empty list and killed the process before
# `--network` had even been read.  See config.load.

app = flask.Flask(__name__)
app.jinja_options['extensions'] = ['jinja2.ext.loopcontrols']


class Hex64Converter(BaseConverter):
    regex = '[0-9a-fA-F]{64}'


class EvmTxConverter(BaseConverter):
    regex = '0[xX][0-9a-fA-F]{64}'


class EvmAddrConverter(BaseConverter):
    regex = '0[xX][0-9a-fA-F]{40}'


app.url_map.converters['hex64'] = Hex64Converter
app.url_map.converters['evmtx'] = EvmTxConverter
app.url_map.converters['evmaddr'] = EvmAddrConverter


def git_revision():
    try:
        r = subprocess.run(['git', '-C', os.path.dirname(os.path.abspath(__file__)),
                            'rev-parse', '--short=9', 'HEAD'],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                           timeout=5)
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:               # noqa: BLE001 -- not a git checkout, or no git
        pass
    return '(unknown)'


GIT_REV = git_revision()


# --- template plumbing -----------------------------------------------------------------

for name, func in (
        ('bdx', fmt.bdx), ('wbdx', fmt.wbdx), ('si', fmt.si), ('ago', fmt.ago),
        ('reltime', fmt.reltime), ('duration', fmt.duration),
        ('format_datetime', fmt.format_datetime),
        ('from_timestamp', fmt.from_timestamp), ('ellipsize', fmt.ellipsize),
        ('hex0x', fmt.hex0x), ('percent', fmt.percent),
        ('fromjson', json.loads)):
    app.add_template_filter(func, name)


# The explorer ships no JavaScript at all -- not a script tag, not an inline handler;
# the only dynamic behaviour on a page is a meta refresh -- so `script-src 'none'` costs
# nothing and is worth more than every other header here combined: it is what makes an
# injected script inert even if a template one day forgets to escape something.
#
# The rest follows what the pages actually load.  Styles come from this origin plus the
# Google Fonts stylesheet, and `'unsafe-inline'` is needed for the handful of `style="`
# attributes in the templates -- it weakens style-src only, which with no script is not a
# route to execution.  Fonts come from gstatic, images and forms from here alone.
# `frame-ancestors` is the clickjacking defence; `base-uri` stops an injected <base> from
# re-pointing every relative link on the page.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'none'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; "
    "img-src 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'"
)

SECURITY_HEADERS = {
    'Content-Security-Policy': CONTENT_SECURITY_POLICY,
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'no-referrer',
}


@app.after_request
def add_global_headers(response):
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    response.headers.setdefault('Cache-Control', 'no-store')
    # CORS belongs to the JSON API, which exists to be read by other services.  The
    # pages do not need it, and a header that is set everywhere by default is one nobody
    # revisits when a page later grows something worth reading cross-origin.
    if flask.request.path.startswith('/api/'):
        response.headers.setdefault('Access-Control-Allow-Origin', '*')
    return response


@app.context_processor
def template_globals():
    now = datetime.now(timezone.utc)
    return {
        'config': {x: getattr(config, x) for x in dir(config) if not x.startswith('__')},
        'server': {'datetime': now, 'timestamp': now.timestamp(), 'revision': GIT_REV},
        'fmt': fmt,
    }


@app.route('/style.css')
def css():
    return flask.send_from_directory('static', 'style.css')


# --- shared state ------------------------------------------------------------------------

_chains = None
_gateway = None


def chains():
    """The configured EVM chains, built once."""
    global _chains
    if _chains is None:
        _chains = {int(c['chain_id']): evm.Chain(c) for c in config.evm_chains}
    return _chains


def chain(chain_id):
    return chains().get(int(chain_id))


# A page number arrives from the URL and is multiplied by the page size to make an
# OFFSET.  Unbounded, that product leaves the range SQLite can hold and the query raises
# `OverflowError: Python int too large to convert to SQLite INTEGER` -- a 500 anyone can
# ask for.  The index will never hold this many rows, so a page past the cap is empty
# either way; capping keeps the answer the empty page it already was.
MAX_PAGE = 1000000


def page_offset(page, per_page):
    """The OFFSET for `page`, capped so it cannot leave SQLite's integer range."""
    return max(0, min(int(page), MAX_PAGE)) * per_page


def bounded_arg(name, default, low, high):
    """A whole number from the query string, held between `low` and `high`.

    Out of range is clamped rather than refused, which is what the paging already does
    for a page past the end.  Nonsense is the default: a querystring is typed by hand
    often enough that `?limit=all` should answer the question rather than raise.

    The lower bound is not decoration.  SQLite reads a negative LIMIT as *no limit*, so
    `?limit=-1` would quietly return the whole table in one response -- the cap this
    argument exists to enforce, removed by the argument itself.
    """
    try:
        value = int(flask.request.args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


# What of a committee reply may be shown.
#
# `bridge_get_committee` answers the Rust signer as well as this explorer, and most of
# its reply is addressed to the signer: `ips` are the members' public addresses from
# their uptime proofs and `x25519_keys` are their mesh channel keys, which together are
# the address book a signer needs to build its mesh without a peers file.  Served to a
# reader they are something else -- the current committee's reachability, in one request.
#
# Mainnet draws 20 members and needs 14 to sign, so seven unreachable members stall the
# bridge.  The membership is public and must be (a custody surface that will not say who
# holds the key cannot be audited), but naming WHERE those members are is a separate
# disclosure, and one the Beldex blockchain explorer already declines to make: its master
# node page renders `pubkey_ed` and the stake, never `public_ip`, though the RPC serves
# all three.  This keeps the bridge explorer to the same line.
#
# `signer_keys` goes too.  It is an identity rather than an address, so it is the mildest
# of the three, but nothing here reads it and an allowlist keeps only what is read.
PUBLIC_COMMITTEE_FIELDS = ('epoch', 'height', 'members', 'threshold', 'size', 'active',
                           'status')


def public_committee(reply):
    """A committee reply as a reader may see it: identity, never reachability."""
    if not reply:
        return reply
    return {k: v for k, v in reply.items() if k in PUBLIC_COMMITTEE_FIELDS}


# What of a chain's configuration may be shown.  An allowlist rather than a denylist:
# the configuration is operator-written and grows, and the next field added to it should
# have to be named here before it reaches a reader, instead of being published by
# default and noticed later.
#
# `rpc` is the field this exists for.  It is an endpoint the operator chose, and with
# Alchemy, Infura and QuickNode the API key sits in the URL path, so serialising it hands
# a billable credential to anyone who asks for a transfer.  Nothing on a page or in the
# API needs it: templates read `name`, `tx_url` and `address_url`, `matching` reads
# `name` and `confirmations`, and `evm.Chain` connects from `self.urls`, not from the
# dict that is handed out here.
PUBLIC_CHAIN_FIELDS = ('chain_id', 'name', 'contract', 'deploy_block', 'confirmations',
                       'tx_url', 'address_url')


def chain_cfg(chain_id):
    """A chain's config as a plain dict, with a usable name even for an unknown chain.

    Only the fields in `PUBLIC_CHAIN_FIELDS`: everything this returns is attached to rows
    that templates render and the JSON API serialises, so it is a public view of the
    configuration and not the configuration itself.

    An unknown chain id can only come out of the index, which means the configuration
    changed under a row that is already there.  Showing the id is better than a 500.
    """
    c = chain(chain_id)
    if c is not None:
        return {k: v for k, v in c.cfg.items() if k in PUBLIC_CHAIN_FIELDS}
    return {'chain_id': int(chain_id), 'name': 'chain {}'.format(chain_id),
            'confirmations': 12}


def gateway():
    """The bridge gateway's address: configured, or discovered once at startup."""
    global _gateway
    if _gateway is None:
        if config.gateway:
            _gateway = config.gateway
        else:
            found, _count = beldex_rpc.find_bridge_gateway()
            _gateway = found
    return _gateway


def chain_tip(chain_id):
    """A chain's current block, or None when it cannot be reached.

    None travels: matching.confirmations turns it into an unknown count rather than
    zero, so a page says it could not reach the chain instead of asserting that nothing
    has confirmed.
    """
    c = chain(chain_id)
    if c is None:
        return None
    try:
        return c.tip()
    except Exception:               # noqa: BLE001 -- an unreachable chain is not an error here
        return None


def index_db():
    return db.readonly(config.database)


def live_state(fresh=False):
    """Everything a page needs about the bridge right now.

    The daemon calls are fired first and collected after the EVM reads, so the two sides
    overlap.  The EVM reads are not futures -- web3 is synchronous -- but they are only
    a handful of `eth_call`s and they are cached for a few seconds below.
    """
    gw = gateway()
    seconds = 0 if fresh else 5
    info_f = beldex_rpc.get_info(cache_seconds=1 if not fresh else 0)
    reserves_f = beldex_rpc.bridge_get_reserves(gw, cache_seconds=seconds) if gw else None
    gwinfo_f = beldex_rpc.get_gateway_info(gw, cache_seconds=seconds) if gw else None

    chain_state = {}
    for cid, c in chains().items():
        try:
            chain_state[cid] = _cached_chain_state(c, fresh)
        except Exception as e:      # noqa: BLE001 -- an unreachable chain must not 500
            chain_state[cid] = {'chain_id': cid, 'name': c.name,
                                'contract': c.address, 'error': str(e)}

    info = info_f.get() or {}
    reserves = reserves_f.get() if reserves_f else None
    gwinfo = gwinfo_f.get() if gwinfo_f else None
    bridge = matching.bridge_status(reserves, gwinfo, chain_state)
    frontier, frontier_source = matching.beldex_frontier(
        info, config.beldex_fallback_confirmations)
    return {
        'info': info,
        'tip': int(info.get('height', 0)) - 1 if info else None,
        'frontier': frontier,
        'frontier_source': frontier_source,
        'reserves': reserves,
        'gateway_info': gwinfo,
        'gateway': gw,
        'chain_state': chain_state,
        'bridge': bridge,
    }


_chain_state_cache = {}


def _cached_chain_state(c, fresh=False):
    """A chain's contract state, re-read at most every few seconds.

    Each read is a dozen `eth_call`s; doing that per page view would hammer a public
    endpoint for numbers that change on the scale of minutes.
    """
    import time
    now = time.time()
    hit = _chain_state_cache.get(c.chain_id)
    if hit and not fresh and now - hit[0] < 5:
        return hit[1]
    state = c.read_state()
    _chain_state_cache[c.chain_id] = (now, state)
    return state


def transfer_rows(deposits, redeems, state):
    """Deposits and redeems with their state worked out, ready for a table."""
    out_dep, out_red = [], []
    now = time.time()           # one clock for the page, so no two rows disagree on it
    for d in deposits:
        row = dict(d)
        row['status'] = matching.deposit_state(
            d, frontier=state['frontier'], tip=state['tip'], bridge=state['bridge'],
            now=now)
        out_dep.append(row)
    for r in redeems:
        row = dict(r)
        cfg = chain_cfg(r['chain_id'])
        c = chain(r['chain_id'])
        tip = None
        if c is not None:
            try:
                tip = c.tip()
            except Exception:       # noqa: BLE001
                tip = None
        row['chain'] = cfg
        row['status'] = matching.redeem_state(
            r, chain=cfg, tip=tip, bridge=state['bridge'])
        out_red.append(row)
    return out_dep, out_red


# --- pages ---------------------------------------------------------------------------

@app.route('/')
@app.route('/autorefresh/<int:refresh>')
@app.route('/page/<int:page>')
def home(refresh=None, page=0):
    state = live_state()
    conn = index_db()
    per_page = config.transfers_per_page
    offset = page_offset(page, per_page)
    deposits = db.recent_deposits(conn, per_page, offset)
    redeems = db.recent_redeems(conn, per_page, offset)
    deposits, redeems = transfer_rows(deposits, redeems, state)

    committee = public_committee(beldex_rpc.bridge_get_committee().get()) or {}
    cursors = {c['source']: c for c in db.all_cursors(conn)}

    return flask.render_template(
        'index.html', refresh=refresh, page=page, state=state,
        deposits=deposits, redeems=redeems, committee=committee,
        cursors=cursors, counts=db.counts(conn),
        unmatched_releases=db.unmatched_release_count(conn),
        backing=matching.backing_check(state['bridge'], state['chain_state']))


@app.route('/search')
def search():
    """One box for every id a user might have.

    Each kind of id goes to exactly one page, so there is no guessing and no "did you
    mean".  A Beldex *sender* cannot be looked up at all -- Beldex inputs are private --
    and neither can a release *recipient*, because a release pays one-time output keys;
    the search page says both plainly rather than returning nothing and letting the user
    wonder.
    """
    value = (flask.request.args.get('value') or '').strip()
    state = live_state()

    if not value:
        return flask.render_template('search.html', state=state, value=value)

    if fmt.is_evm_address(value):
        return flask.redirect(flask.url_for('address', address=value.lower()), code=302)

    conn = index_db()

    if fmt.is_evm_tx(value):
        tx = fmt.hex0x(value)
        # An EVM transaction can hold a mint, a redeem, or neither.
        redeems = db.redeem(conn, tx)
        if redeems:
            r = redeems[0]
            return flask.redirect(flask.url_for(
                'redeem_page', chain_id=r['chain_id'], evm_txid=tx,
                log_index=r['log_index']), code=302)
        mints = db.mints_by_tx(conn, tx)
        if mints:
            m = mints[0]
            return flask.redirect(flask.url_for(
                'deposit_page', txid=m['beldex_txid'],
                out_index=m['output_index']), code=302)
        paid = db.releases_by_ref(conn, tx)
        if paid:
            return flask.redirect(flask.url_for(
                'release_page', txid=paid[0]['txid']), code=302)

    if fmt.is_beldex_txid(value):
        txid = value.lower()
        if db.deposit(conn, txid):
            return flask.redirect(flask.url_for('deposit_page', txid=txid), code=302)
        if db.withdrawal(conn, txid):
            return flask.redirect(flask.url_for('release_page', txid=txid), code=302)

    if fmt.is_beldex_address(value):
        if fmt.is_gateway_address(value):
            return flask.redirect(flask.url_for('reserves'), code=302)
        return flask.redirect(flask.url_for('beldex_address', address=value), code=302)

    return flask.render_template('not_found.html', state=state, value=value,
                                 kind=_describe_query(value)), 404


def _describe_query(value):
    """What the user most likely typed, so the not-found page can say something useful.

    A Beldex transaction id and an EVM transaction hash are both 32 bytes, so bare hex
    is genuinely ambiguous and only the `0x` tells them apart.  Asking `is_evm_tx` first
    therefore described *every* unfound Beldex txid as an EVM hash -- and the page then
    offered EVM reasons to someone who had just deposited BDX.  The search itself tries
    both and is unaffected; this only picks which explanation to print, so it goes with
    the prefix the user actually typed and the page says the other kind is possible.
    """
    if fmt.is_evm_address(value):
        return 'evm_address'
    if str(value or '').strip().lower().startswith('0x') and fmt.is_evm_tx(value):
        return 'evm_tx'
    if fmt.is_beldex_txid(value):
        return 'beldex_txid'
    if fmt.is_evm_tx(value):
        return 'evm_tx'
    if fmt.is_beldex_address(value):
        return 'beldex_address'
    return 'unknown'


@app.route('/deposit/<hex64:txid>')
@app.route('/deposit/<hex64:txid>/<int:out_index>')
@app.route('/deposit/<hex64:txid>/<int:out_index>/<int:raw>')
def deposit_page(txid, out_index=None, raw=0):
    """A deposit → mint transfer.

    Without an output index this shows every gateway output of the transaction: one
    Beldex tx may pay the gateway several times and each is a separate transfer, with
    its own mint and its own state.
    """
    txid = txid.lower()
    state = live_state()
    conn = index_db()
    rows = db.deposit(conn, txid, out_index)
    if not rows:
        # No deposit row -- but a mint may name this txid anyway, when the Beldex side of
        # the index has not reached that height.  Showing the mint is more honest than a
        # "not found" page for a transfer that plainly happened.
        rows = [db.mint_as_transfer(m) for m in db.mints_for_deposit(conn, txid, out_index)]
    if not rows:
        return flask.render_template('not_found.html', state=state, value=txid,
                                     kind='beldex_txid'), 404

    transfers = []
    for d in rows:
        t = dict(d)
        t['status'] = matching.deposit_state(
            d, frontier=state['frontier'], tip=state['tip'], bridge=state['bridge'])
        t['chain'] = chain_cfg(d['mint_chain_id']) if d['mint_chain_id'] else None
        transfers.append(t)

    return flask.render_template('deposit.html', state=state, txid=txid,
                                 transfers=transfers, raw=raw,
                                 stale_after=matching.MINT_STALE_AFTER)


@app.route('/redeem/<evmtx:evm_txid>')
@app.route('/redeem/<evmtx:evm_txid>/<int:log_index>')
@app.route('/redeem/<int:chain_id>/<evmtx:evm_txid>/<int:log_index>')
@app.route('/redeem/<int:chain_id>/<evmtx:evm_txid>/<int:log_index>/<int:raw>')
def redeem_page(evm_txid, log_index=None, chain_id=None, raw=0):
    """A redeem → release transfer.

    The chain id is part of the canonical URL because a transaction hash only identifies
    a burn once you know which chain it was on; the shorter forms are accepted and
    resolved from the index, since in practice hashes do not collide across chains.
    """
    evm_txid = fmt.hex0x(evm_txid)
    state = live_state()
    conn = index_db()
    rows = db.redeem(conn, evm_txid, log_index, chain_id)
    if not rows:
        # The burn is not indexed.  If a gateway release names it, the user is asking
        # about a transfer we do know the end of, so show them that rather than nothing.
        paid = db.releases_by_ref(conn, evm_txid, log_index, chain_id)
        if paid:
            return flask.redirect(
                flask.url_for('release_page', txid=paid[0]['txid']), code=302)
        return flask.render_template('not_found.html', state=state, value=evm_txid,
                                     kind='evm_tx'), 404

    gw = gateway()
    # Ask the daemon directly whether each burn was discharged.  Our index only knows
    # what it has scanned; the daemon knows the whole chain, so its answer is the one to
    # show when the two differ.
    answered = {}
    if gw:
        refs = [(r['chain_id'], fmt.bare_hex(r['tx_hash']), r['log_index']) for r in rows]
        reply = beldex_rpc.release_ref_status(gw, refs).get()
        if reply and 'discharged' in reply:
            for ref, ok in zip(refs, reply['discharged']):
                answered[(ref[0], ref[2])] = ok

    transfers = []
    for r in rows:
        cfg = chain_cfg(r['chain_id'])
        tip = chain_tip(r['chain_id'])
        t = dict(r)
        t['chain'] = cfg
        t['status'] = matching.redeem_state(
            r, chain=cfg, tip=tip, bridge=state['bridge'],
            released=answered.get((r['chain_id'], r['log_index'])))
        t['fee'] = (state['chain_state'].get(r['chain_id']) or {}).get('redemption_fee')
        t['payout'] = (r['amount'] - t['fee']) if t['fee'] is not None else None
        transfers.append(t)

    return flask.render_template('redeem.html', state=state, evm_txid=evm_txid,
                                 transfers=transfers, raw=raw)


@app.route('/release/<hex64:txid>')
@app.route('/release/<hex64:txid>/<int:raw>')
def release_page(txid, raw=0):
    """A gateway withdrawal, by its Beldex txid: the release side of a redeem."""
    txid = txid.lower()
    state = live_state()
    conn = index_db()
    rows = db.release_by_txid(conn, txid)
    w = db.withdrawal(conn, txid)
    if not rows and not w:
        return flask.render_template('not_found.html', state=state, value=txid,
                                     kind='beldex_txid'), 404
    transfers = []
    for r in rows:
        cfg = chain_cfg(r['chain_id'])
        t = dict(r)
        t['chain'] = cfg
        t['status'] = matching.redeem_state(r, chain=cfg, tip=chain_tip(r['chain_id']),
                                            bridge=state['bridge'], released=True)
        transfers.append(t)
    # dict(), not the sqlite3.Row: the raw view hands this straight to tojson.
    return flask.render_template('release.html', state=state, txid=txid,
                                 withdrawal=dict(w) if w else None,
                                 transfers=transfers, raw=raw)


@app.route('/address/<evmaddr:address>')
@app.route('/address/<evmaddr:address>/<int:raw>')
def address(address, raw=0):
    """An EVM address: its mints, its redeems, and its wBDX balance now."""
    address = address.lower()
    state = live_state()
    conn = index_db()
    mints = db.mints_to(conn, address)
    redeems = db.redeems_from(conn, address)
    mints, redeems = transfer_rows(mints, redeems, state)

    balances = {}
    for cid, c in chains().items():
        balances[cid] = {'chain': chain_cfg(cid), 'balance': c.balance_of(address)}

    return flask.render_template('address.html', state=state, address=address,
                                 mints=mints, redeems=redeems, balances=balances,
                                 raw=raw)


@app.route('/beldex-address/<string:address>')
def beldex_address(address):
    """A Beldex address: the redeems asking to be paid to it.

    Only redeems.  A release pays one-time output keys, so the Beldex chain never names
    the recipient; the address is public solely because `RedeemToNative` carries it in
    plaintext.  Deposits *from* this address cannot be found either, because Beldex
    inputs are private.  The page says so.
    """
    state = live_state()
    parsed_network, parsed_kind = fmt.beldex_address_kind(address)
    if parsed_network is None:
        return flask.render_template('not_found.html', state=state, value=address,
                                     kind='unknown'), 404
    conn = index_db()
    redeems = db.redeems_to_beldex(conn, address)
    _, redeems = transfer_rows([], redeems, state)
    return flask.render_template('beldex_address.html', state=state, address=address,
                                 network=parsed_network, kind=parsed_kind,
                                 redeems=redeems)


@app.route('/reserves')
@app.route('/reserves/<int:raw>')
def reserves(raw=0):
    state = live_state()
    conn = index_db()
    snapshots = db.reserve_snapshots(conn)
    return flask.render_template(
        'reserves.html', state=state, snapshots=snapshots, raw=raw,
        backing=matching.backing_check(state['bridge'], state['chain_state']),
        chart=_reserve_chart(snapshots))


def _reserve_chart(snapshots):
    """An inline SVG of locked BDX against wBDX supply.

    Drawn server-side rather than with a chart library, because the rest of the site has
    no JavaScript and a reserve chart is not worth introducing one for.

    It still has to be readable, which means an axis to measure against and a way to read
    one sample.  Both are done without script: gridlines and ticks are just lines and
    text, and the hover read is a row of transparent bands, one per sample, each holding
    an SVG <title>.  The browser shows that as a tooltip on its own, so a reader gets the
    crosshair behaviour of a charting library from markup a server can render.
    """
    if len(snapshots) < 2:
        return None
    points = []
    for s in snapshots:
        supply = sum(json.loads(s['supply']).values())
        points.append((s['timestamp'], s['gateway_balance'], supply, s['height']))

    t0, t1 = points[0][0], points[-1][0]
    span = max(1, t1 - t0)
    high = max(max(p[1], p[2]) for p in points) or 1
    # Room on the left for value labels and underneath for times; without it the axis
    # text either overlaps the plot or is clipped by the viewBox.
    width, height = 1100, 240
    left, right, top, bottom = 78, 18, 16, 30
    plot_w, plot_h = width - left - right, height - top - bottom

    def x_of(t):
        return left + plot_w * (t - t0) / span

    def y_of(v):
        return top + plot_h * (1 - v / high)

    def xy(t, v):
        return '{:.1f},{:.1f}'.format(x_of(t), y_of(v))

    # Four bands is enough to judge a magnitude without crowding a 240px-tall plot.
    gridlines = [{'y': round(y_of(high * f), 1),
                  'value': int(high * f),
                  'label': fmt.bdx(int(high * f), decimals=0)}
                 for f in (0, 0.25, 0.5, 0.75, 1.0)]

    # Start, middle and end only: a tick per sample would be unreadable at this width.
    # The anchor is set per tick rather than in CSS, because the first and last sit on the
    # plot's edges and a centred label there would hang outside the viewBox and be clipped.
    xticks = [{'x': round(x_of(t), 1), 'label': fmt.format_datetime(t)[11:16], 'anchor': a}
              for t, a in ((t0, 'start'), (t0 + span // 2, 'middle'), (t1, 'end'))]

    # One hover band per sample, each spanning half way to its neighbours, so every x
    # position in the plot belongs to exactly one sample and none of them overlap.
    bands = []
    for i, (t, bal, sup, h) in enumerate(points):
        x = x_of(t)
        lo = left if i == 0 else (x + x_of(points[i - 1][0])) / 2
        hi = left + plot_w if i == len(points) - 1 else (x + x_of(points[i + 1][0])) / 2
        bands.append({
            'x': round(lo, 1), 'w': round(max(1.0, hi - lo), 1),
            'title': '{}  ·  Beldex block {}\nBDX locked {}\nwBDX supply {}'.format(
                fmt.format_datetime(t), h, fmt.bdx(bal, decimals=4),
                fmt.wbdx(sup, decimals=4)),
        })

    return {
        'width': width, 'height': height,
        'left': left, 'top': top, 'plot_w': plot_w, 'plot_h': plot_h,
        'locked': ' '.join(xy(t, b) for t, b, _, _ in points),
        'supply': ' '.join(xy(t, s) for t, _, s, _ in points),
        'gridlines': gridlines, 'xticks': xticks, 'bands': bands,
        'samples': len(points),
        'high': high, 'from': t0, 'to': t1,
    }


@app.route('/committee')
@app.route('/committee/<int:raw>')
def committee(raw=0):
    state = live_state()
    committee_f = beldex_rpc.bridge_get_committee(cache_seconds=10)
    seats_f = beldex_rpc.bridge_get_seats(cache_seconds=10)
    standby_f = beldex_rpc.bridge_get_standby(cache_seconds=10)
    conn = index_db()
    rotations = [e for e in db.contract_events(conn, limit=200)
                 if e['name'] in ('Rotated', 'RotationProposed', 'RotationVetoed',
                                  'StandbySet', 'StandbyTakeoverStarted',
                                  'StandbyTakeoverCompleted', 'StandbyTakeoverCancelled',
                                  'BreakGlassSignerSet')]
    return flask.render_template(
        'committee.html', state=state,
        committee=public_committee(committee_f.get()) or {},
        seats=seats_f.get() or {}, standby=standby_f.get() or {},
        rotations=rotations, raw=raw)


@app.route('/events')
@app.route('/events/page/<int:page>')
def events(page=0):
    state = live_state()
    conn = index_db()
    per_page = 100
    offset = page_offset(page, per_page)
    contract = db.contract_events(conn, per_page, offset)
    gateway_evs = db.gateway_events(conn, per_page, offset)
    for e in contract:
        e['chain'] = chain_cfg(e['chain_id'])
        e['description'] = evm.EVENT_DESCRIPTIONS.get(e['name'], e['name'])
        e['alarming'] = e['name'] in evm.ALARMING_EVENTS
    return flask.render_template('events.html', state=state, contract=contract,
                                 gateway_events=gateway_evs, page=page)


@app.route('/qr/<string:address>')
def qr(address):
    """A QR code for a Beldex or EVM address, as the blockchain explorer does."""
    if not (fmt.is_beldex_address(address) or fmt.is_evm_address(address)):
        flask.abort(404)
    img = qrcode.make(address, border=2)
    buf = BytesIO()
    img.save(buf, format='PNG')
    return flask.Response(buf.getvalue(), mimetype='image/png')


# --- JSON API ---------------------------------------------------------------------------
#
# The same data the pages show.  Amounts stay in atomic units: a JSON consumer wants the
# exact integer, and 1e-9 rounding is the sort of thing that goes unnoticed until it is
# summed over a reserve.

def _json(data, status=200):
    return flask.Response(json.dumps(data, indent=1, default=str) + '\n',
                          status=status, mimetype='application/json')


@app.route('/api/status')
def api_status():
    state = live_state()
    conn = index_db()
    return _json({
        'network': state['info'].get('nettype'),
        'beldex_height': state['tip'],
        'beldex_frontier': state['frontier'],
        'beldex_frontier_source': state['frontier_source'],
        'gateway': state['gateway'],
        'bridge': state['bridge'],
        'chains': state['chain_state'],
        'index': {'counts': db.counts(conn),
                  'cursors': [dict(c) for c in db.all_cursors(conn)]},
    })


@app.route('/api/reserves')
def api_reserves():
    state = live_state()
    b = state['bridge']
    return _json({
        'gateway': state['gateway'],
        'gateway_balance': b['gateway_balance'],
        'wbdx_supply': b['supply'],
        'wbdx_supply_total': b['total_supply'],
        'difference': b['difference'],
        'release_window': {
            'window_id': b['window_id'],
            'window_blocks': b['window_blocks'],
            'released': b['epoch_released'],
            'cap': b['release_cap'],
            'per_tx_max': b['release_per_tx_max'],
        },
        'backing': matching.backing_check(b, state['chain_state']),
    })


@app.route('/api/committee')
def api_committee():
    return _json({
        'committee': public_committee(beldex_rpc.bridge_get_committee().get()),
        'seats': beldex_rpc.bridge_get_seats().get(),
        'standby': beldex_rpc.bridge_get_standby().get(),
    })


@app.route('/api/transfer/deposit/<hex64:txid>')
@app.route('/api/transfer/deposit/<hex64:txid>/<int:out_index>')
def api_deposit(txid, out_index=None):
    state = live_state()
    conn = index_db()
    txid = txid.lower()
    rows = db.deposit(conn, txid, out_index)
    if not rows:
        rows = [db.mint_as_transfer(m) for m in db.mints_for_deposit(conn, txid, out_index)]
    if not rows:
        return _json({'error': 'no such deposit'}, 404)
    out = []
    for d in rows:
        item = dict(d)
        item['status'] = matching.deposit_state(
            d, frontier=state['frontier'], tip=state['tip'], bridge=state['bridge'])
        out.append(item)
    return _json({'deposits': out})


@app.route('/api/transfer/redeem/<evmtx:evm_txid>')
@app.route('/api/transfer/redeem/<evmtx:evm_txid>/<int:log_index>')
def api_redeem(evm_txid, log_index=None):
    state = live_state()
    conn = index_db()
    evm_txid = fmt.hex0x(evm_txid)
    rows = db.redeem(conn, evm_txid, log_index)
    if not rows:
        paid = db.releases_by_ref(conn, evm_txid, log_index)
        if paid:
            return _json({'redeems': [], 'releases': [dict(w) for w in paid],
                          'note': 'the burn itself is not in this index; these are the '
                                  'gateway releases that name it'})
        return _json({'error': 'no such redeem'}, 404)
    out = []
    for r in rows:
        cfg = chain_cfg(r['chain_id'])
        item = dict(r)
        item['status'] = matching.redeem_state(r, chain=cfg,
                                               tip=chain_tip(r['chain_id']),
                                               bridge=state['bridge'])
        out.append(item)
    return _json({'redeems': out})


@app.route('/api/address/<evmaddr:address>')
def api_address(address):
    address = address.lower()
    conn = index_db()
    balances = {}
    for cid, c in chains().items():
        balances[cid] = c.balance_of(address)
    return _json({
        'address': address,
        'wbdx_balance': balances,
        'mints': [dict(r) for r in db.mints_to(conn, address)],
        'redeems': [dict(r) for r in db.redeems_from(conn, address)],
    })


@app.route('/api/events')
def api_events():
    return _json({'events': db.contract_events(index_db(), 200)})


@app.route('/api/transfers')
def api_transfers():
    conn = index_db()
    n = bounded_arg('limit', 50, 1, config.max_transfers_per_page)
    # Through transfer_rows, exactly as the home page's tables are built: the list used
    # to hand back bare rows, so a caller could not tell a minted transfer from a stuck
    # one without a second request per transfer -- the one question the API is for.
    deposits, redeems = transfer_rows(db.recent_deposits(conn, n),
                                      db.recent_redeems(conn, n), live_state())
    return _json({'deposits': deposits, 'redeems': redeems})


@app.errorhandler(db.NoIndex)
def no_index(e):
    """The indexer has not written the database yet.

    On a fresh deployment the web app is usually up before the indexer has finished its
    first pass, so this is an ordinary state and gets an ordinary page -- with the
    command to fix it -- rather than a stack trace.  503 and not 404: the resource is
    expected to exist shortly, and a crawler should come back.
    """
    if flask.request.path.startswith('/api/'):
        return _json({'error': 'no index yet', 'detail': str(e)}, 503)
    try:
        state = live_state()
    except Exception:               # noqa: BLE001 -- this page must work with beldexd down too
        state = {'info': {}, 'bridge': {}, 'chain_state': {}}
    return flask.render_template('no_index.html', state=state), 503


@app.errorhandler(404)
def not_found(e):                   # noqa: ARG001
    if flask.request.path.startswith('/api/'):
        return _json({'error': 'not found'}, 404)
    try:
        state = live_state()
    except Exception:               # noqa: BLE001 -- 404 must work with beldexd down
        state = {'info': {}, 'bridge': {}, 'chain_state': {}}
    return flask.render_template('not_found.html', state=state,
                                 value=flask.request.path, kind='unknown'), 404


if __name__ == '__main__':
    # Development only; production runs under uwsgi (see contrib/).
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument('--network', choices=('mainnet', 'testnet', 'devnet'))
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=5000)
    p.add_argument('--debug', action='store_true')
    args = p.parse_args()
    config.load(args.network)
    app.run(host=args.host, port=args.port, debug=args.debug)
    sys.exit(0)
