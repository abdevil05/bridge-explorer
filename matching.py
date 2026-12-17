"""Where a transfer is, and -- when it is not finished -- why not.

Everything here is a pure function over plain dicts, so it is tested against recorded
RPC and log fixtures without a devnet.  Two rules it keeps:

**Match on what the two chains agreed on, nothing else.**  A deposit is minted when a
`Minted` event names its `(beldexTxid, outputIndex)`; that pair is the contract's own
replay key, so a match here means the contract will refuse a second mint.  A redeem is
released when a gateway withdrawal's `gateway_release_ref` names its
`(chain_id, evm_txid, log_index)`; consensus requires that ref on every withdrawal from
a bridge reserve gateway, so there is no releasing without one.  Amounts are never
matched on: they are a *check*, not a key, and two transfers may share one.

**Never claim more than the chain proves.**  Everything between "the chain says it
happened" and "the chain says the other side happened" is reported as waiting, with the
reason the chain supports.  The committee signing is not observable from outside, so
there is no "signed" state that is asserted -- only inferred as "waiting", until the
mint or release lands.
"""

import time

# The states a transfer passes through, in order.  `waiting` carries a reason.
PENDING = 'pending'        # seen on the source chain, not yet final there
WAITING = 'waiting'        # final on the source chain, not yet done on the target
DONE = 'done'              # the target chain has it
UNKNOWN = 'unknown'        # not in the index at all

# How long a confirmed deposit may sit unminted before an operator should look at it.
#
# This is the signer's own threshold.  Once the committee signs a mint, the payload is
# kept in the signer's mint outbox and re-delivered every five minutes until the
# contract's `processedDeposits` shows it landed; after an hour unminted the signer warns
# that something structural is wrong -- a relayer with no gas, a paused contract, a
# rotated-out key -- and after seven days it gives up and asks for a person.  Showing the
# same hour here means an operator sees what the signer saw without reading its logs.
#
# Nothing is ever *stuck* because of this flag: re-delivery is safe for ever, since the
# contract permanently refuses a deposit it has already minted.  The flag only says the
# wait has stopped being ordinary.
MINT_STALE_AFTER = 60 * 60


def confirmations(height, tip):
    """Blocks on top of `height`, counting the block itself as one.

    None when it cannot be worked out -- no block, or no tip because the chain could not
    be reached.  Returning 0 for that would read as "not confirmed yet", which is a claim
    about the chain rather than an admission that we did not reach it, and on a released
    transfer it produced the plain contradiction "Released, 0 confirmations".
    """
    if height is None or tip is None:
        return None
    if tip < height:
        return 0
    return tip - height + 1


def beldex_frontier(info, fallback_confirmations=None):
    """The height at or below which a Beldex block cannot be reorganised.

    `get_info.immutable_height` is the master-node checkpoint frontier, and is the gate
    bridge/signer/src/beldex_watcher.rs uses before it will act on a deposit.  A chain
    with too few master nodes to checkpoint never reports it at all -- a local devnet
    never does -- and there the signer takes an opt-in `top - n` fallback instead
    (BRIDGE_SIGNER_BELDEX_CONFIRMATIONS).  Mirror that exactly, including that a
    reported checkpoint always wins: the fallback can only ever apply to a chain with no
    frontier of its own, and must never widen one that has.

    Returns (frontier_height, source) where source is 'checkpoint' or 'fallback', or
    (None, None) when the chain has no frontier and no fallback is configured.
    """
    if info is None:
        return None, None
    checkpoint = info.get('immutable_height')
    if checkpoint is not None:
        return int(checkpoint), 'checkpoint'
    if fallback_confirmations is None:
        return None, None
    # get_info.height is the chain height: one past the top block.
    top = int(info.get('height', 0)) - 1
    return max(0, top - int(fallback_confirmations)), 'fallback'


def deposit_state(dep, *, frontier, tip, bridge, now=None):
    """Where one deposit → mint transfer stands.

    `dep` is a row from db.recent_deposits/db.deposit: the deposit's own fields plus
    `mint_*`, which are NULL until a mint names it.
    `frontier` is the Beldex finality frontier, or None if the chain reports none.
    `bridge` is the live bridge status from bridge_status().
    `now` is the current unix time, for the stale check; None reads the clock.

    Returns a dict the templates render directly: state, a one-line label, the reason it
    is waiting, the timeline steps, and `stale` -- see MINT_STALE_AFTER.
    """
    height = dep['height']

    # The mint is on chain but the deposit is not in the index: the Beldex indexer has
    # not reached that height, or it is older than the index goes back.  The transfer is
    # finished -- the contract will not mint that deposit twice -- so say so, and say
    # plainly which half is missing rather than reporting "not found".
    if height is None:
        return {
            'state': DONE if dep['mint_tx_hash'] else UNKNOWN,
            'label': 'Minted' if dep['mint_tx_hash'] else 'Unknown',
            'reason': 'the mint is on the EVM chain, but the Beldex deposit it names is '
                      'not in this index yet',
            'confirmations': None,
            'final': True,
            'stale': False,
            'waiting_for': None,
            'steps': _steps([
                ('Deposit sent', True, 'named by the mint; not indexed'),
                ('Confirmed on Beldex', True, 'implied by the mint below'),
                ('Signed by the committee', True, 'implied by the mint below'),
                ('Minted', bool(dep['mint_tx_hash']), None),
            ]),
        }

    confs = confirmations(height, tip)
    final = frontier is not None and height <= frontier

    if dep['mint_tx_hash']:
        return {
            'state': DONE,
            'label': 'Minted',
            'reason': None,
            'confirmations': confs,
            'final': True,
            'stale': False,
            'waiting_for': None,
            'steps': _steps([
                ('Deposit sent', True, 'Beldex block {}'.format(height)),
                ('Confirmed on Beldex', True, _final_text(frontier, height)),
                ('Signed by the committee', True, 'implied by the mint below'),
                ('Minted', True, None),
            ]),
        }

    if not final:
        return {
            'state': PENDING,
            'label': 'Confirming on Beldex',
            'reason': _confirming_reason(frontier, height, tip),
            'confirmations': confs,
            'final': False,
            'stale': False,
            'waiting_for': None,
            'steps': _steps([
                ('Deposit sent', True, 'Beldex block {}'.format(height)),
                ('Confirmed on Beldex', False, _confirming_reason(frontier, height, tip)),
                ('Signed by the committee', False, None),
                ('Minted', False, None),
            ]),
        }

    waiting_for = mint_wait_secs(dep, now)
    reason = _mint_wait_reason(dep, bridge)
    return {
        'state': WAITING,
        'label': 'Waiting to be minted',
        'reason': reason,
        'confirmations': confs,
        'final': True,
        'stale': is_mint_stale(dep, now),
        'waiting_for': waiting_for,
        'steps': _steps([
            ('Deposit sent', True, 'Beldex block {}'.format(height)),
            ('Confirmed on Beldex', True, _final_text(frontier, height)),
            ('Signed by the committee', False, 'not observable from outside'),
            ('Minted', False, reason),
        ]),
    }


def mint_wait_secs(dep, now=None):
    """How long this deposit has been on the Beldex chain, or None without a timestamp."""
    ts = dep['timestamp'] if 'timestamp' in dep.keys() else None
    if ts is None:
        return None
    if now is None:
        now = time.time()
    return max(0, int(now) - int(ts))


def is_mint_stale(dep, now=None):
    """Has this unminted deposit waited past the signer's own warning threshold?

    A deposit carrying no bridge memo is never stale.  It names no chain and no address,
    so the committee never signed a mint for it and never will: it is a plain payment to
    the gateway, not a bridge transfer that is running late.  Flagging those would bury
    the real ones.  The deposit page says so in its own words.
    """
    if not dep['has_memo']:
        return False
    waited = mint_wait_secs(dep, now)
    return waited is not None and waited >= MINT_STALE_AFTER


def _confs_text(confs, chain_name):
    """The confirmation note for a step, which has to admit when it does not know."""
    if confs is None:
        return 'confirmation count not known: {} was not reachable'.format(chain_name)
    return '{} confirmation{}'.format(confs, '' if confs == 1 else 's')


def redeem_state(red, *, chain, tip, bridge, released=None):
    """Where one redeem → release transfer stands.

    `red` is a row from db.recent_redeems/db.redeem: the burn's fields plus `release_*`,
    which are NULL until a gateway withdrawal names it.
    `chain` is the config entry for the chain the burn happened on.
    `released` is the daemon's own answer from `gateway_release_ref_status`, when it was
    asked: True, False, or None for "not asked".  It is authoritative over our index --
    the daemon has the whole chain, the index only what it has scanned -- so a `True`
    here is reported even when no withdrawal row has been indexed yet.
    """
    block = red['block_number']
    confs = confirmations(block, tip)
    need = int(chain.get('confirmations', 12))
    final = confs is not None and confs >= need

    if red['release_txid']:
        return {
            'state': DONE,
            'label': 'Released',
            'reason': None,
            'confirmations': confs,
            'needed': need,
            'final': True,
            'steps': _steps([
                ('wBDX burned', True, '{} block {}'.format(chain['name'], block)),
                ('Confirmed on {}'.format(chain['name']), True,
                 _confs_text(confs, chain['name'])),
                ('Signed by the committee', True, 'implied by the release below'),
                ('BDX released', True, None),
            ]),
        }

    if released:
        # The daemon says this burn was discharged, but the withdrawal is not in our
        # index yet -- it is below the indexer's cursor, or outside the window it keeps.
        # Say what the daemon says, and say that we cannot show the tx.
        return {
            'state': DONE,
            'label': 'Released',
            'reason': 'the daemon records this burn as released, but the release '
                      'transaction is not in the index yet',
            'confirmations': confs,
            'needed': need,
            'final': True,
            'steps': _steps([
                ('wBDX burned', True, '{} block {}'.format(chain['name'], block)),
                ('Confirmed on {}'.format(chain['name']), True,
                 _confs_text(confs, chain['name'])),
                ('Signed by the committee', True, 'implied by the release'),
                ('BDX released', True, 'transaction not indexed yet'),
            ]),
        }

    if not final:
        reason = 'waiting for confirmations on {}: {} of {}'.format(
            chain['name'], confs, need)
        return {
            'state': PENDING,
            'label': 'Confirming on {}'.format(chain['name']),
            'reason': reason,
            'confirmations': confs,
            'needed': need,
            'final': False,
            'steps': _steps([
                ('wBDX burned', True, '{} block {}'.format(chain['name'], block)),
                ('Confirmed on {}'.format(chain['name']), False, reason),
                ('Signed by the committee', False, None),
                ('BDX released', False, None),
            ]),
        }

    return {
        'state': WAITING,
        'label': 'Waiting to be released',
        'reason': _release_wait_reason(red, bridge),
        'confirmations': confs,
        'needed': need,
        'final': True,
        'steps': _steps([
            ('wBDX burned', True, '{} block {}'.format(chain['name'], block)),
            ('Confirmed on {}'.format(chain['name']), True,
             _confs_text(confs, chain['name'])),
            ('Signed by the committee', False, 'not observable from outside'),
            ('BDX released', False, _release_wait_reason(red, bridge)),
        ]),
    }


# --- why a transfer is waiting ---------------------------------------------------------
#
# Only reasons the chain actually supports.  When nothing explains the wait, say that
# rather than invent one: an honest "nothing is blocking it; the committee has not
# submitted it yet" is more use than a guess.

def _confirming_reason(frontier, height, tip):
    if frontier is None:
        return ('this chain publishes no checkpoint, so the explorer cannot say when a '
                'deposit is final')
    return 'waiting for the Beldex checkpoint to pass block {} (it is at {})'.format(
        height, frontier)


def _final_text(frontier, height):
    if frontier is None:
        return None
    return 'checkpointed at {}'.format(frontier)


def _mint_wait_reason(dep, bridge):
    if bridge.get('paused_chains'):
        return 'the wBDX contract on {} is paused, so no mint can be submitted'.format(
            ', '.join(bridge['paused_chains']))
    if bridge.get('takeover_running'):
        return ('a standby takeover is running: the committee is handing the signing key '
                'over, and mints resume once it completes')
    cap = bridge.get('mint_cap_reached')
    if cap:
        return ('{}’s mint window cap is used up ({} of {} this window); minting '
                'resumes when the window rolls over'.format(
                    cap['chain'], cap['minted'], cap['cap']))
    if not dep['has_memo']:
        return ('this gateway payment carries no bridge memo, so it names no EVM chain '
                'or address: it is a plain deposit, not a bridge transfer')
    if bridge.get('frozen'):
        return 'the bridge gateway is frozen by governance'
    return ('nothing on either chain is blocking it; the committee has not submitted the '
            'mint yet')


def _release_wait_reason(red, bridge):
    if bridge.get('takeover_running'):
        return ('a standby takeover is running: the committee is handing the signing key '
                'over, and releases resume once it completes')
    if bridge.get('frozen'):
        return 'the bridge gateway is frozen by governance, which refuses every withdrawal'
    if bridge.get('release_cap_reached'):
        r = bridge['release_cap_reached']
        return ('the gateway’s release window cap is used up ({} of {} this window); '
                'releases resume when the window rolls over'.format(
                    r['released'], r['cap']))
    per_tx = bridge.get('release_per_tx_max')
    if per_tx and red['amount'] > per_tx:
        return ('this burn is larger than the gateway’s per-withdrawal maximum, so no '
                'single release can pay it')
    fee = bridge.get('redemption_fee', {}).get(red['chain_id'])
    if fee is not None and red['amount'] <= fee:
        return ('this burn does not exceed the contract’s redemption fee, so a release '
                'would pay nothing')
    return ('nothing on either chain is blocking it; the committee has not submitted the '
            'release yet')


def _steps(items):
    return [{'name': n, 'done': d, 'note': note} for n, d, note in items]


# --- the live bridge status the reasons are read from ------------------------------------

def bridge_status(reserves, gateway_info, chain_state):
    """One picture of the bridge, from the daemon and each chain's contract.

    `reserves` is `bridge_get_reserves`, `gateway_info` is `get_gateway_info`, and
    `chain_state` is {chain_id: dict} of the contract views read by evm.read_state().

    Returns the dict the home page shows and the wait reasons above read.
    """
    reserves = reserves or {}
    gateway_info = gateway_info or {}
    chain_state = chain_state or {}

    paused = [s['name'] for s in chain_state.values() if s.get('paused')]
    takeover = bool(gateway_info.get('takeover_started_height')) or any(
        s.get('takeover_started_at') for s in chain_state.values())

    gateway_balance = int(reserves.get('gateway_balance', 0))

    # A chain we could not read contributes None, never 0.  This is the proof-of-reserves
    # number: treating an unreachable chain as an empty one makes a down RPC endpoint
    # look exactly like a chain with no wBDX on it, and turns the difference -- the one
    # figure a reader would act on -- into a fabrication.  Unknown has to stay unknown
    # and say so.
    supply = {}
    for cid, st in chain_state.items():
        raw = st.get('total_supply')
        supply[cid] = None if st.get('error') or raw is None else int(raw)
    unreadable = sorted(cid for cid, v in supply.items() if v is None)
    supply_complete = not unreadable
    total_supply = sum(v for v in supply.values() if v is not None) if supply_complete \
        else None

    mint_cap_reached = None
    for cid, s in chain_state.items():
        cap, minted = s.get('window_mint_cap'), s.get('window_minted')
        if cap and minted is not None and minted >= cap:
            mint_cap_reached = {'chain': s['name'], 'minted': minted, 'cap': cap}
            break

    released = int(reserves.get('epoch_released', 0))
    release_cap = int(reserves.get('release_cap', 0))
    release_cap_reached = None
    if release_cap and released >= release_cap:
        release_cap_reached = {'released': released, 'cap': release_cap}

    if paused:
        state, state_label = 'paused', 'Paused'
    elif takeover:
        state, state_label = 'takeover', 'Standby takeover running'
    elif gateway_info.get('frozen'):
        state, state_label = 'frozen', 'Gateway frozen'
    elif not reserves.get('registered'):
        state, state_label = 'unknown', 'Gateway not registered'
    else:
        state, state_label = 'active', 'Active'

    return {
        'state': state,
        'state_label': state_label,
        'paused_chains': paused,
        'takeover_running': takeover,
        'frozen': bool(gateway_info.get('frozen')),
        'registered': bool(reserves.get('registered')),
        'bridge_reserve': bool(reserves.get('bridge_reserve')),
        'gateway_balance': gateway_balance,
        'supply': supply,
        'total_supply': total_supply,
        # Which chains could not be read, so a page can name them instead of implying
        # the totals below are complete.
        'unreadable_chains': unreadable,
        'supply_complete': supply_complete,
        # Positive means more BDX is locked than wBDX exists: deposits confirmed but not
        # yet minted.  Negative would mean wBDX exists that no locked BDX backs, which
        # should never happen and is worth showing loudly if it ever does.
        'difference': (gateway_balance - total_supply) if supply_complete else None,
        'epoch_released': released,
        'release_cap': release_cap,
        'release_cap_reached': release_cap_reached,
        'release_per_tx_max': int(reserves.get('per_tx_max', 0)) or None,
        'window_id': reserves.get('window_id'),
        'window_blocks': reserves.get('window_blocks'),
        'mint_cap_reached': mint_cap_reached,
        'committee_threshold': reserves.get('committee_threshold'),
        'bridge_bond': reserves.get('bridge_bond'),
        'slashable_backing': reserves.get('slashable_backing'),
        'redemption_fee': {cid: s.get('redemption_fee') for cid, s in chain_state.items()},
    }


def backing_check(bridge, chain_state):
    """Whether every chain's caps still fit under what a colluding threshold would lose.

    The signers check this at startup and while they run: for each chain, twice the
    window mint cap plus the contract's `bondBackingCapLimit` must fit under the
    daemon's `slashable_backing` (committee_threshold x bridge_bond).  A dashboard that
    shows the reserve should show this too -- it is the number that says a successful
    collusion costs more than it wins.

    Returns a list of {chain, needed, backing, ok}.
    """
    backing = int(bridge.get('slashable_backing') or 0)
    out = []
    for cid, s in (chain_state or {}).items():
        needed = 2 * int(s.get('window_mint_cap') or 0)
        limit = int(s.get('bond_backing_cap_limit') or 0)
        out.append({
            'chain_id': cid,
            'chain': s.get('name', cid),
            'window_mint_cap': int(s.get('window_mint_cap') or 0),
            'bond_backing_cap_limit': limit,
            'needed': needed,
            'backing': backing,
            'ok': backing >= needed and backing >= limit,
        })
    return out
