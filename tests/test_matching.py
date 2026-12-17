"""Joining a deposit to its mint, and a redeem to its release.

These are the rules the whole site rests on, so each one is checked for the thing it
must do *and* the thing it must never do: match on the agreed key, and never on an
amount or an address that two transfers could share.
"""

import pytest

import db
import matching


MINT_TXID = 'a' * 64
OTHER_TXID = 'b' * 64
EVM_TX = '0x' + 'c' * 64


def _deposit(conn, txid=MINT_TXID, out_index=0, height=100, amount=5 * 10**9, memo=1):
    db.put_deposit(conn, {'txid': txid, 'out_index': out_index, 'height': height,
                          'block_hash': 'h{}'.format(height), 'timestamp': 1700000000,
                          'amount': amount, 'has_memo': memo})


def _mint(conn, beldex_txid=MINT_TXID, output_index=0, amount=5 * 10**9,
          tx_hash=EVM_TX, log_index=0, block=10):
    db.put_mint(conn, {'chain_id': 31337, 'tx_hash': tx_hash, 'log_index': log_index,
                       'block_number': block, 'block_hash': '0xb', 'timestamp': 1700000100,
                       'to_addr': '0x' + '1' * 40, 'amount': amount,
                       'beldex_txid': beldex_txid, 'output_index': output_index})


def _redeem(conn, tx_hash=EVM_TX, log_index=0, amount=7 * 10**9, block=20,
            beldex_addr='gwD…'):
    db.put_redeem(conn, {'chain_id': 31337, 'tx_hash': tx_hash, 'log_index': log_index,
                         'block_number': block, 'block_hash': '0xb', 'timestamp': 1700000200,
                         'from_addr': '0x' + '2' * 40, 'amount': amount,
                         'beldex_addr': beldex_addr})


def _withdrawal(conn, txid=OTHER_TXID, ref=(31337, EVM_TX, 0), height=200, amount=7 * 10**9):
    db.put_withdrawal(conn, {'txid': txid, 'height': height, 'block_hash': 'h',
                             'timestamp': 1700000300, 'amount_in': amount, 'fee': 10**8,
                             'ref_chain_id': ref[0] if ref else None,
                             'ref_evm_txid': ref[1] if ref else None,
                             'ref_log_index': ref[2] if ref else None})


# --- deposit ↔ mint -------------------------------------------------------------------

def test_deposit_matches_its_mint(conn):
    _deposit(conn)
    _mint(conn)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    assert row['mint_tx_hash'] == EVM_TX
    assert row['mint_amount'] == 5 * 10**9


def test_output_index_is_part_of_the_key(conn):
    """A second gateway output of the same tx is a different transfer.

    The contract's replay key is keccak(beldexTxid, outputIndex) for exactly this
    reason: a tx may pay the gateway several times.  Matching on the txid alone would
    show one mint against every output of the transaction.
    """
    _deposit(conn, out_index=0, amount=5 * 10**9)
    _deposit(conn, out_index=1, amount=9 * 10**9)
    _mint(conn, output_index=1, amount=9 * 10**9)

    zero = db.deposit(conn, MINT_TXID, 0)[0]
    one = db.deposit(conn, MINT_TXID, 1)[0]
    assert zero['mint_tx_hash'] is None
    assert one['mint_tx_hash'] == EVM_TX


def test_amount_alone_never_matches(conn):
    """Two deposits of the same size are not interchangeable."""
    _deposit(conn, txid=MINT_TXID, amount=5 * 10**9)
    _deposit(conn, txid=OTHER_TXID, amount=5 * 10**9)
    _mint(conn, beldex_txid=OTHER_TXID, amount=5 * 10**9)

    assert db.deposit(conn, MINT_TXID, 0)[0]['mint_tx_hash'] is None
    assert db.deposit(conn, OTHER_TXID, 0)[0]['mint_tx_hash'] == EVM_TX


def test_mint_arriving_before_its_deposit_still_joins(conn):
    """Order does not matter, because the match is a join and not a stored link."""
    _mint(conn)
    assert db.deposit(conn, MINT_TXID, 0) == []
    _deposit(conn)
    assert db.deposit(conn, MINT_TXID, 0)[0]['mint_tx_hash'] == EVM_TX


def test_a_mint_with_a_different_amount_is_still_the_match_but_is_flagged(conn):
    """The key is the pair, not the amount; a mismatch is shown, not hidden.

    Silently refusing to match would be worse: the user would see their deposit as
    unminted while wBDX for it exists.
    """
    _deposit(conn, amount=5 * 10**9)
    _mint(conn, amount=4 * 10**9)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    assert row['mint_tx_hash'] == EVM_TX
    assert row['mint_amount'] != row['amount']


# --- redeem ↔ release -------------------------------------------------------------------

def test_redeem_matches_its_release(conn):
    _redeem(conn)
    _withdrawal(conn)
    row = db.redeem(conn, EVM_TX, 0)[0]
    assert row['release_txid'] == OTHER_TXID


def test_log_index_is_part_of_the_key(conn):
    """Two redeems in one transaction release separately."""
    _redeem(conn, log_index=0, amount=7 * 10**9)
    _redeem(conn, log_index=1, amount=3 * 10**9)
    _withdrawal(conn, txid=OTHER_TXID, ref=(31337, EVM_TX, 1))

    assert db.redeem(conn, EVM_TX, 0)[0]['release_txid'] is None
    assert db.redeem(conn, EVM_TX, 1)[0]['release_txid'] == OTHER_TXID


def test_chain_id_is_part_of_the_key(conn):
    """The same tx hash on another chain is a different burn."""
    _redeem(conn)
    _withdrawal(conn, ref=(56, EVM_TX, 0))
    assert db.redeem(conn, EVM_TX, 0)[0]['release_txid'] is None


def test_withdrawal_without_a_ref_matches_nothing(conn):
    """A gateway withdrawal that names no burn is not a release."""
    _redeem(conn)
    _withdrawal(conn, ref=None)
    assert db.redeem(conn, EVM_TX, 0)[0]['release_txid'] is None


# --- states and reasons ---------------------------------------------------------------

def test_minted_deposit_is_done(conn, bridge_ok):
    _deposit(conn, height=100)
    _mint(conn)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok)
    assert st['state'] == matching.DONE
    assert all(s['done'] for s in st['steps'])


def test_deposit_above_the_frontier_is_pending(conn, bridge_ok):
    _deposit(conn, height=100)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=90, tip=103, bridge=bridge_ok)
    assert st['state'] == matching.PENDING
    assert st['confirmations'] == 4
    assert 'checkpoint' in st['reason']


def test_final_unminted_deposit_is_waiting_with_an_honest_reason(conn, bridge_ok):
    _deposit(conn, height=100)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok)
    assert st['state'] == matching.WAITING
    assert 'nothing on either chain is blocking it' in st['reason']


def test_a_paused_contract_is_given_as_the_reason(conn, bridge_ok):
    _deposit(conn, height=100)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    bridge_ok['paused_chains'] = ['devnet']
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok)
    assert 'paused' in st['reason']


def test_a_memoless_deposit_says_it_is_not_a_bridge_transfer(conn, bridge_ok):
    _deposit(conn, height=100, memo=0)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok)
    assert 'no bridge memo' in st['reason']


def test_committee_signing_is_never_claimed_without_proof(conn, bridge_ok):
    """There is no observable 'signed' state, so an unminted deposit must not show one."""
    _deposit(conn, height=100)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok)
    signed = [s for s in st['steps'] if 'Signed' in s['name']][0]
    assert signed['done'] is False


def test_redeem_waits_for_confirmations(conn, bridge_ok, devnet_chain):
    _redeem(conn, block=20)
    row = db.redeem(conn, EVM_TX, 0)[0]
    devnet_chain['confirmations'] = 12
    st = matching.redeem_state(row, chain=devnet_chain, tip=25, bridge=bridge_ok)
    assert st['state'] == matching.PENDING
    assert '6 of 12' in st['reason']


def test_released_redeem_is_done(conn, bridge_ok, devnet_chain):
    _redeem(conn)
    _withdrawal(conn)
    row = db.redeem(conn, EVM_TX, 0)[0]
    st = matching.redeem_state(row, chain=devnet_chain, tip=100, bridge=bridge_ok)
    assert st['state'] == matching.DONE


def test_the_daemon_outranks_the_index_on_whether_a_burn_was_released(conn, bridge_ok,
                                                                     devnet_chain):
    """gateway_release_ref_status sees the whole chain; our index sees what it scanned."""
    _redeem(conn)
    row = db.redeem(conn, EVM_TX, 0)[0]
    st = matching.redeem_state(row, chain=devnet_chain, tip=100, bridge=bridge_ok,
                               released=True)
    assert st['state'] == matching.DONE
    assert 'not in the index yet' in st['reason']


def test_release_cap_is_given_as_the_reason(conn, bridge_ok, devnet_chain):
    _redeem(conn)
    row = db.redeem(conn, EVM_TX, 0)[0]
    bridge_ok['release_cap_reached'] = {'released': 1, 'cap': 1}
    st = matching.redeem_state(row, chain=devnet_chain, tip=100, bridge=bridge_ok)
    assert 'window cap is used up' in st['reason']


def test_a_burn_at_or_below_the_fee_says_so(conn, bridge_ok, devnet_chain):
    _redeem(conn, amount=10**8)
    row = db.redeem(conn, EVM_TX, 0)[0]
    st = matching.redeem_state(row, chain=devnet_chain, tip=100, bridge=bridge_ok)
    assert 'redemption fee' in st['reason']


# --- the finality frontier ----------------------------------------------------------------

def test_checkpoint_frontier_is_used_when_the_chain_has_one():
    f, source = matching.beldex_frontier({'height': 500, 'immutable_height': 400}, 3)
    assert (f, source) == (400, 'checkpoint')


def test_a_checkpoint_always_beats_the_fallback():
    """The fallback must only ever apply to a chain with no frontier of its own.

    bridge/signer/src/beldex_watcher.rs is explicit about this: the moment the daemon
    reports a checkpoint it wins outright, so the fallback can never widen a frontier.
    """
    f, _ = matching.beldex_frontier({'height': 500, 'immutable_height': 400}, 1)
    assert f == 400          # not 498, which the fallback would have given


def test_fallback_applies_only_without_a_checkpoint():
    f, source = matching.beldex_frontier({'height': 500}, 3)
    assert (f, source) == (496, 'fallback')


def test_no_checkpoint_and_no_fallback_means_no_frontier():
    assert matching.beldex_frontier({'height': 500}, None) == (None, None)


def test_confirmations_count_the_block_itself():
    assert matching.confirmations(100, 100) == 1
    assert matching.confirmations(100, 103) == 4
    assert matching.confirmations(100, 99) == 0


# --- bridge status ----------------------------------------------------------------------

def test_status_reports_the_reserve_difference():
    st = matching.bridge_status(
        {'registered': True, 'gateway_balance': 1000},
        {'registered': True},
        {31337: {'name': 'a', 'total_supply': 400},
         56: {'name': 'b', 'total_supply': 300}})
    assert st['total_supply'] == 700
    assert st['difference'] == 300


def test_paused_beats_takeover_in_the_headline():
    st = matching.bridge_status(
        {'registered': True}, {'takeover_started_height': 5},
        {31337: {'name': 'devnet', 'paused': True}})
    assert st['state'] == 'paused'


def test_backing_check_fails_when_caps_outgrow_the_bond():
    st = matching.bridge_status({'registered': True, 'slashable_backing': 100}, {}, {})
    rows = matching.backing_check(st, {31337: {'name': 'devnet', 'window_mint_cap': 60,
                                               'bond_backing_cap_limit': 0}})
    assert rows[0]['needed'] == 120
    assert rows[0]['ok'] is False


# --- an unreadable chain is not an empty one ----------------------------------------

def _reserves(balance=10 * 10**9):
    return {'registered': True, 'bridge_reserve': True, 'gateway_balance': balance}


def test_an_unreadable_chain_makes_the_supply_unknown_not_zero():
    """The whole point of the reserves page is comparing two independently read numbers.

    If a chain that cannot be read counted as zero supply, a dead RPC endpoint would be
    indistinguishable from a chain carrying no wBDX, and the difference -- the figure a
    reader would act on -- would be invented rather than measured.
    """
    st = matching.bridge_status(_reserves(), {}, {
        31337: {'name': 'devnet', 'error': 'connection refused'}})
    assert st['supply'] == {31337: None}
    assert st['total_supply'] is None
    assert st['difference'] is None
    assert st['supply_complete'] is False
    assert st['unreadable_chains'] == [31337]


def test_one_unreadable_chain_among_several_still_blocks_the_total():
    """A partial sum is not a reserves figure: it would understate the supply."""
    st = matching.bridge_status(_reserves(), {}, {
        56: {'name': 'bsc', 'total_supply': 4 * 10**9},
        31337: {'name': 'devnet', 'error': 'timeout'}})
    assert st['supply'] == {56: 4 * 10**9, 31337: None}
    assert st['total_supply'] is None
    assert st['difference'] is None
    assert st['unreadable_chains'] == [31337]


def test_every_chain_readable_gives_a_real_difference():
    st = matching.bridge_status(_reserves(10 * 10**9), {}, {
        56: {'name': 'bsc', 'total_supply': 4 * 10**9},
        31337: {'name': 'devnet', 'total_supply': 1 * 10**9}})
    assert st['total_supply'] == 5 * 10**9
    assert st['difference'] == 5 * 10**9
    assert st['supply_complete'] is True
    assert st['unreadable_chains'] == []


def test_a_chain_with_a_genuine_zero_supply_still_counts():
    """Zero is a real reading; only a missing one is unknown."""
    st = matching.bridge_status(_reserves(), {}, {
        31337: {'name': 'devnet', 'total_supply': 0}})
    assert st['supply'] == {31337: 0}
    assert st['total_supply'] == 0
    assert st['difference'] == 10 * 10**9
    assert st['supply_complete'] is True


# --- one chain indexed, not the other ---------------------------------------------------

def test_a_mint_without_an_indexed_deposit_is_still_findable(conn):
    """A user holding their mint hash must not be told "not found".

    The deposit joins start from the Beldex side, which hides a mint whose deposit the
    indexer has not reached -- exactly when an answer is most wanted.
    """
    _mint(conn)
    assert db.deposit(conn, MINT_TXID, 0) == []
    rows = db.mints_for_deposit(conn, MINT_TXID, 0)
    assert len(rows) == 1
    assert db.mints_by_tx(conn, EVM_TX)[0]['beldex_txid'] == MINT_TXID


def test_a_release_without_its_indexed_burn_is_still_findable_by_the_evm_hash(conn):
    """The mirror of the case above, on the redeem side.

    A user who redeemed holds the EVM transaction hash, not the Beldex release txid.  The
    redeem joins start from `evm_redeem`, so with only the Beldex side indexed -- an EVM
    node that is down, behind, or not configured -- that hash finds nothing, even though
    the release naming it is sitting in the index and is the half the user wants: proof
    they were paid.  `releases_by_ref` reads the ref straight off the withdrawal.
    """
    _withdrawal(conn)
    assert db.redeem(conn, EVM_TX) == [], 'the burn itself is deliberately not indexed'
    rows = db.releases_by_ref(conn, EVM_TX)
    assert len(rows) == 1
    assert rows[0]['txid'] == OTHER_TXID
    assert rows[0]['ref_chain_id'] == 31337


def test_releases_by_ref_distinguishes_log_index_and_chain(conn):
    """Two burns can share a transaction hash; only the whole ref identifies one."""
    _withdrawal(conn, txid=MINT_TXID, ref=(31337, EVM_TX, 0))
    _withdrawal(conn, txid=OTHER_TXID, ref=(31337, EVM_TX, 1))
    assert len(db.releases_by_ref(conn, EVM_TX)) == 2
    assert db.releases_by_ref(conn, EVM_TX, 1)[0]['txid'] == OTHER_TXID
    assert db.releases_by_ref(conn, EVM_TX, 1, 56) == [], 'wrong chain must not match'


def test_a_mint_without_its_deposit_reads_as_done_and_says_what_is_missing(conn, bridge_ok):
    _mint(conn)
    row = db.mint_as_transfer(db.mints_for_deposit(conn, MINT_TXID, 0)[0])
    st = matching.deposit_state(row, frontier=None, tip=None, bridge=bridge_ok)
    assert st['state'] == matching.DONE
    assert 'not in this index yet' in st['reason']
    assert row['amount'] is None, 'the deposit amount must not be invented from the mint'


# --- an unknown confirmation count --------------------------------------------------

def test_confirmations_are_unknown_not_zero_when_the_tip_is_missing():
    """Zero is a claim about the chain; None is an admission we did not reach it."""
    assert matching.confirmations(10, None) is None
    assert matching.confirmations(None, 10) is None
    assert matching.confirmations(10, 10) == 1, 'the block counts as one'
    assert matching.confirmations(10, 12) == 3
    assert matching.confirmations(10, 9) == 0, 'a tip behind the block is genuinely zero'


def test_a_released_redeem_does_not_claim_zero_confirmations(conn, bridge_ok, devnet_chain):
    """"Released" beside "0 confirmations" is a contradiction the page used to print."""
    _redeem(conn)
    _withdrawal(conn)
    row = db.redeem(conn, EVM_TX, 0)[0]
    st = matching.redeem_state(row, chain=devnet_chain, tip=None, bridge=bridge_ok)
    assert st['state'] == matching.DONE
    assert st['confirmations'] is None
    note = [s['note'] for s in st['steps'] if s['name'].startswith('Confirmed on')][0]
    assert 'not known' in note
    assert '0 confirmations' not in note


def test_an_unknown_count_does_not_pass_for_final(conn, bridge_ok, devnet_chain):
    """Not knowing the depth must never satisfy the confirmation threshold."""
    _redeem(conn)
    row = db.redeem(conn, EVM_TX, 0)[0]
    st = matching.redeem_state(row, chain=devnet_chain, tip=None, bridge=bridge_ok)
    assert st['final'] is False
    assert st['confirmations'] is None


# --- the stale-mint flag ---------------------------------------------------------------
#
# The committee's signer keeps a signed mint in an outbox and re-delivers it until the
# contract takes it, warning after an hour that something structural is wrong.  These
# tests pin the explorer to that same hour, and to the cases where saying "overdue"
# would be wrong.

DEP_TS = 1700000000             # every _deposit() above is stamped with this


def test_a_fresh_unminted_deposit_is_not_overdue(conn, bridge_ok):
    _deposit(conn, height=100)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok,
                                now=DEP_TS + 60)
    assert st['state'] == matching.WAITING
    assert st['stale'] is False
    assert st['waiting_for'] == 60


def test_an_unminted_deposit_goes_overdue_on_the_signers_own_hour(conn, bridge_ok):
    _deposit(conn, height=100)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    just_under = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok,
                                        now=DEP_TS + matching.MINT_STALE_AFTER - 1)
    on_the_hour = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok,
                                         now=DEP_TS + matching.MINT_STALE_AFTER)
    assert just_under['stale'] is False
    assert on_the_hour['stale'] is True
    assert matching.MINT_STALE_AFTER == 3600


def test_a_minted_deposit_is_never_overdue_however_old(conn, bridge_ok):
    _deposit(conn, height=100)
    _mint(conn)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok,
                                now=DEP_TS + 30 * 86400)
    assert st['state'] == matching.DONE
    assert st['stale'] is False


def test_a_deposit_still_confirming_is_never_overdue(conn, bridge_ok):
    # Age alone does not make a deposit late: until Beldex finalises it, the committee is
    # not allowed to mint it, so there is nothing to chase.
    _deposit(conn, height=100)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=90, tip=103, bridge=bridge_ok,
                                now=DEP_TS + 30 * 86400)
    assert st['state'] == matching.PENDING
    assert st['stale'] is False


def test_a_memoless_deposit_is_never_overdue(conn, bridge_ok):
    # It names no chain and no address, so no mint was ever signed for it.  Calling it
    # overdue would report a bridge fault for a plain payment to the gateway.
    _deposit(conn, height=100, memo=0)
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok,
                                now=DEP_TS + 30 * 86400)
    assert st['state'] == matching.WAITING
    assert st['stale'] is False
    assert 'no bridge memo' in st['reason']


def test_a_deposit_with_no_timestamp_is_not_guessed_at(conn, bridge_ok):
    db.put_deposit(conn, {'txid': MINT_TXID, 'out_index': 0, 'height': 100,
                          'block_hash': 'h100', 'timestamp': None,
                          'amount': 5 * 10**9, 'has_memo': 1})
    row = db.deposit(conn, MINT_TXID, 0)[0]
    st = matching.deposit_state(row, frontier=150, tip=160, bridge=bridge_ok,
                                now=DEP_TS + 30 * 86400)
    assert st['stale'] is False
    assert st['waiting_for'] is None


def test_the_overdue_count_matches_the_per_row_flag(conn, bridge_ok):
    cutoff = DEP_TS + matching.MINT_STALE_AFTER
    _deposit(conn, txid=MINT_TXID, height=100)                  # overdue
    _deposit(conn, txid=OTHER_TXID, height=100)                 # overdue
    _deposit(conn, txid='c' * 64, height=100, memo=0)           # no memo: excluded
    _deposit(conn, txid='d' * 64, height=900)                   # unconfirmed: excluded
    _deposit(conn, txid='e' * 64, height=100)
    _mint(conn, beldex_txid='e' * 64, tx_hash='0x' + 'e' * 64)  # minted: excluded
    assert db.stale_deposit_count(conn, cutoff - matching.MINT_STALE_AFTER, 150) == 2
    rows = db.recent_deposits(conn, 50)
    flagged = [r for r in rows
               if matching.deposit_state(r, frontier=150, tip=160, bridge=bridge_ok,
                                         now=cutoff)['stale']]
    assert len(flagged) == 2


def test_no_finality_frontier_means_no_overdue_count(conn):
    _deposit(conn, height=100)
    assert db.stale_deposit_count(conn, DEP_TS + 10 ** 6, None) == 0
