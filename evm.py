"""The EVM side: the wBDX contract's logs and its public state.

The explorer only reads.  `eth_getLogs` over the contract address gives every event it
has ever emitted, and `eth_call` gives the state a page needs to explain a wait -- the
caps, the fee, whether it is paused, which key is signing.

`wbdx_abi.json` is a copy of `out/WrappedBDX.sol/WrappedBDX.json`'s `abi`, vendored so
the explorer needs no foundry build to run.  Refresh it with
`forge build && python3 -c '...'` as the README describes when the contract changes.
"""

import json
import os

from web3 import Web3
from web3.exceptions import ContractLogicError

ABI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'wbdx_abi.json')

with open(ABI_PATH) as f:
    ABI = json.load(f)

# The two events a transfer is made of.  Everything else is governance or ERC-20 noise.
MINT_EVENT = 'Minted'
REDEEM_EVENT = 'RedeemToNative'

# Events worth keeping for the governance/safety page.  ERC-20 `Transfer` and `Approval`
# are deliberately left out: they are the token's ordinary traffic, not the bridge's, and
# indexing them would dwarf everything else.  `Paused`/`Unpaused` (no underscore) come
# from OpenZeppelin's PausableUpgradeable and duplicate `Paused_`/`Unpaused_`, so only
# the contract's own underscore-suffixed pair is kept.
GOVERNANCE_EVENTS = [
    'RotationProposed', 'Rotated', 'RotationVetoed', 'VetoedProposalCleared',
    'PendingRotationDropped', 'BreakGlassSignerSet',
    'StandbySet', 'StandbyTakeoverStarted', 'StandbyTakeoverCancelled',
    'StandbyTakeoverCompleted', 'StandbyTakeoverDelaySet',
    'Paused_', 'Unpaused_',
    'CapsSet', 'MinRedeemAmountSet', 'RedemptionFeeConfigured',
    'BondBackingCapLimitSet', 'BeldexNetworkConfigured',
    'AdminTransferStarted', 'AdminTransferred', 'GuardianSet',
    'SignerAdded', 'SignerRemoved',
    'Upgraded', 'Initialized',
]

# How each event reads in a sentence, for the events page.  Anything not named here
# falls back to its own name and raw arguments.
EVENT_DESCRIPTIONS = {
    'RotationProposed': 'A new signing key was proposed',
    'Rotated': 'The signing key rotated',
    'RotationVetoed': 'A guardian vetoed the proposed key',
    'VetoedProposalCleared': 'A vetoed proposal was cleared',
    'PendingRotationDropped': 'A pending rotation was dropped',
    'BreakGlassSignerSet': 'The admin set the signer directly (break glass)',
    'StandbySet': 'A standby key was named',
    'StandbyTakeoverStarted': 'The standby began taking over',
    'StandbyTakeoverCancelled': 'A standby takeover was cancelled',
    'StandbyTakeoverCompleted': 'The standby completed its takeover',
    'StandbyTakeoverDelaySet': 'The takeover delay was changed',
    'Paused_': 'The contract was paused',
    'Unpaused_': 'The contract was unpaused',
    'CapsSet': 'The mint caps were changed',
    'MinRedeemAmountSet': 'The minimum redeem amount was changed',
    'RedemptionFeeConfigured': 'The redemption fee was set',
    'BondBackingCapLimitSet': 'The bond backing cap limit was set',
    'BeldexNetworkConfigured': 'The Beldex network was configured',
    'AdminTransferStarted': 'An admin transfer was started',
    'AdminTransferred': 'The admin changed',
    'GuardianSet': 'The guardian changed',
    'SignerAdded': 'A signer was added',
    'SignerRemoved': 'A signer was removed',
    'Upgraded': 'The implementation was upgraded',
    'Initialized': 'The contract was initialized',
}

# Events that should stand out on the page, because they change what the bridge will do.
ALARMING_EVENTS = {'Paused_', 'StandbyTakeoverStarted', 'RotationVetoed',
                   'BreakGlassSignerSet', 'Upgraded'}


class Chain:
    """One configured EVM chain and its wBDX contract.

    `rpc` may be a list; each is tried in turn, so a flaky public endpoint does not
    stop the indexer.  No endpoint is ever trusted over another -- they all serve the
    same chain, and a disagreement shows up as a reorg, which is handled anyway.
    """

    def __init__(self, cfg):
        self.cfg = dict(cfg)
        self.chain_id = int(cfg['chain_id'])
        self.name = cfg.get('name') or 'chain {}'.format(self.chain_id)
        self.address = Web3.to_checksum_address(cfg['contract'])
        self.deploy_block = int(cfg.get('deploy_block', 0))
        self.confirmations = int(cfg.get('confirmations', 12))
        urls = cfg['rpc']
        self.urls = [urls] if isinstance(urls, str) else list(urls)
        self._w3 = None
        self._url = None

    # --- connection ---------------------------------------------------------------

    @property
    def w3(self):
        if self._w3 is None:
            self._connect()
        return self._w3

    def _connect(self):
        last = None
        for url in self.urls:
            try:
                w3 = Web3(Web3.HTTPProvider(url, request_kwargs={'timeout': 20}))
                if w3.eth.chain_id != self.chain_id:
                    raise RuntimeError(
                        '{} reports chain id {}, expected {}'.format(
                            url, w3.eth.chain_id, self.chain_id))
                self._w3, self._url = w3, url
                return
            except Exception as e:      # noqa: BLE001 -- any failure means try the next
                last = e
        raise RuntimeError('no usable RPC for chain {}: {}'.format(self.chain_id, last))

    def drop_connection(self):
        """Forget the current endpoint, so the next call tries them all again."""
        self._w3 = None

    @property
    def contract(self):
        return self.w3.eth.contract(address=self.address, abi=ABI)

    # --- reading ------------------------------------------------------------------

    def tip(self):
        return self.w3.eth.block_number

    def frontier(self):
        """The block at or below which a log is treated as final on this chain.

        A log in block B has `tip - B + 1` confirmations, so it is final once
        `B <= tip - confirmations + 1`.  The depth matches the signer's chain registry,
        so the explorer never calls a burn actionable before the signer would.
        """
        return max(0, self.tip() - self.confirmations + 1)

    def block_hash(self, number):
        return self.w3.eth.get_block(number)['hash'].hex()

    def logs(self, from_block, to_block):
        """Every log the contract emitted in a block range, oldest first.

        Decoded against the ABI; an undecodable log (an event this ABI does not know,
        after an upgrade) is skipped rather than failing the whole range.
        """
        raw = self.w3.eth.get_logs({
            'address': self.address,
            'fromBlock': from_block,
            'toBlock': to_block,
        })
        contract = self.contract
        by_topic = {}
        for ev in contract.events:
            try:
                by_topic[ev.build_filter().event_topic] = ev
            except Exception:           # noqa: BLE001 -- anonymous events have no topic
                continue

        out = []
        for log in raw:
            if not log['topics']:
                continue
            ev = by_topic.get(log['topics'][0])
            if ev is None:
                continue
            try:
                decoded = ev().process_log(log)
            except Exception:           # noqa: BLE001 -- wrong ABI version for this log
                continue
            out.append({
                'name': decoded['event'],
                'args': {k: _jsonable(v) for k, v in decoded['args'].items()},
                'block_number': log['blockNumber'],
                'block_hash': _hex(log['blockHash']),
                'tx_hash': _hex(log['transactionHash']),
                'log_index': log['logIndex'],
            })
        out.sort(key=lambda e: (e['block_number'], e['log_index']))
        return out

    def block_timestamps(self, numbers):
        """{block_number: unix time} for the blocks given, fetched once each."""
        out = {}
        for n in sorted(set(numbers)):
            try:
                out[n] = self.w3.eth.get_block(n)['timestamp']
            except Exception:           # noqa: BLE001 -- a pruned or reorged-away block
                out[n] = None
        return out

    def read_state(self):
        """The contract's public state, as one dict.

        Everything a page needs to say what the bridge will and will not do right now.
        A call that reverts -- an older deployment without a getter -- leaves its key
        out rather than failing the lot.
        """
        c = self.contract
        state = {'chain_id': self.chain_id, 'name': self.name,
                 'contract': self.address}
        for key, fn in (
                ('total_supply', 'totalSupply'),
                ('paused', 'paused'),
                ('current_signer', 'currentSigner'),
                ('key_epoch', 'keyEpoch'),
                ('pending_signer', 'pendingSigner'),
                ('pending_key_epoch', 'pendingKeyEpoch'),
                ('pending_activate_at', 'pendingActivateAt'),
                ('rotation_vetoed', 'rotationVetoed'),
                ('rotate_timelock', 'rotateTimelock'),
                ('standby_signer', 'standbySigner'),
                ('takeover_started_at', 'takeoverStartedAt'),
                ('takeover_nonce', 'takeoverNonce'),
                ('takeover_cooldown_until', 'takeoverCooldownUntil'),
                ('standby_takeover_delay', 'standbyTakeoverDelayOrDefault'),
                ('epoch_seconds', 'epochSeconds'),
                ('window_id', 'windowId'),
                ('window_minted', 'windowMinted'),
                ('window_mint_cap', 'windowMintCap'),
                ('per_tx_max', 'perTxMax'),
                ('min_redeem_amount', 'minRedeemAmount'),
                ('redemption_fee', 'redemptionFee'),
                ('bond_backing_cap_limit', 'bondBackingCapLimit'),
                ('admin', 'admin'),
                ('guardian', 'guardian'),
                ('beldex_network', 'beldexNetwork'),
                ('native_release_max', 'NATIVE_RELEASE_MAX'),
        ):
            try:
                state[key] = _jsonable(getattr(c.functions, fn)().call())
            except (ContractLogicError, Exception):   # noqa: BLE001
                continue

        # `windowId` and `windowMinted` are storage, written only when a mint happens.
        # The window actually in force is `block.timestamp / epochSeconds`, and when the
        # clock has moved past the stored one the contract resets `windowMinted` on the
        # next mint.  Reporting the stored number as this window's use would show a cap
        # as spent long after it rolled over, so compute the live window here and say so.
        epoch = state.get('epoch_seconds') or 0
        try:
            now = self.w3.eth.get_block('latest')['timestamp']
        except Exception:               # noqa: BLE001
            now = None
        if epoch and now is not None:
            live = now // epoch
            state['live_window_id'] = live
            state['window_stale'] = live != state.get('window_id')
            state['minted_this_window'] = 0 if state['window_stale'] else \
                state.get('window_minted', 0)
            state['window_ends_at'] = (live + 1) * epoch
        else:
            state['live_window_id'] = state.get('window_id')
            state['window_stale'] = False
            state['minted_this_window'] = state.get('window_minted', 0)
            state['window_ends_at'] = None
        return state

    def balance_of(self, address):
        try:
            return int(self.contract.functions.balanceOf(
                Web3.to_checksum_address(address)).call())
        except Exception:               # noqa: BLE001 -- unreachable chain, bad address
            return None

    def tx_url(self, tx_hash):
        t = self.cfg.get('tx_url')
        return t.format(tx_hash) if t else None

    def address_url(self, address):
        t = self.cfg.get('address_url')
        return t.format(address) if t else None


def _hex(v):
    """A 0x-prefixed lowercase hex string, whatever web3 handed us."""
    if isinstance(v, (bytes, bytearray)):
        return '0x' + bytes(v).hex()
    s = str(v)
    return s.lower() if s.startswith('0x') else '0x' + s.lower()


def _jsonable(v):
    """Make a decoded value storable as JSON, without losing precision.

    Big integers stay integers -- SQLite holds a signed 64-bit integer and every amount
    here is well inside it, and JSON carries them exactly.
    """
    if isinstance(v, (bytes, bytearray)):
        return '0x' + bytes(v).hex()
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    return v


def mint_row(chain_id, log, timestamp):
    """A `Minted` log as an evm_mint row.

    `beldexTxid` comes back as 0x-prefixed hex; the Beldex side writes txids bare, so
    strip it here.  Getting this wrong would silently match nothing at all, which is
    why the matching tests check a real pair end to end.
    """
    a = log['args']
    return {
        'chain_id': chain_id,
        'tx_hash': log['tx_hash'],
        'log_index': log['log_index'],
        'block_number': log['block_number'],
        'block_hash': log['block_hash'],
        'timestamp': timestamp,
        'to_addr': str(a['to']).lower(),
        'amount': int(a['amount']),
        'beldex_txid': str(a['beldexTxid']).lower().removeprefix('0x'),
        'output_index': int(a['outputIndex']),
    }


def redeem_row(chain_id, log, timestamp):
    """A `RedeemToNative` log as an evm_redeem row.

    `beldexAddress` is emitted as `bytes`, holding the base58 address as ASCII -- the
    contract checks the encoding and checksum before it burns, so this decodes.  A
    payload that is not ASCII is kept as hex rather than dropped: it cannot be paid,
    but hiding it would hide a burn that happened.
    """
    a = log['args']
    raw = a['beldexAddress']
    if isinstance(raw, str) and raw.startswith('0x'):
        raw = bytes.fromhex(raw[2:])
    try:
        addr = bytes(raw).decode('ascii')
    except (UnicodeDecodeError, ValueError):
        addr = _hex(raw)
    return {
        'chain_id': chain_id,
        'tx_hash': log['tx_hash'],
        'log_index': log['log_index'],
        'block_number': log['block_number'],
        'block_hash': log['block_hash'],
        'timestamp': timestamp,
        'from_addr': str(a['from']).lower(),
        'amount': int(a['amount']),
        'beldex_addr': addr,
    }


def event_row(chain_id, log, timestamp):
    return {
        'chain_id': chain_id,
        'tx_hash': log['tx_hash'],
        'log_index': log['log_index'],
        'block_number': log['block_number'],
        'block_hash': log['block_hash'],
        'timestamp': timestamp,
        'name': log['name'],
        'args': json.dumps(log['args']),
    }
