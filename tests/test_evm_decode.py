"""Turning a decoded contract log into an index row.

Two conversions here are easy to get wrong and fail silently rather than loudly:
the Beldex txid's 0x prefix (a mismatch matches nothing, forever) and the redeem
address, which arrives as bytes holding ASCII.
"""

import evm
from conftest import fixture

LOGS = fixture('evm_logs.json')


def test_mint_row_strips_the_0x_from_the_beldex_txid():
    """The Beldex side writes txids bare; a mismatch here breaks every deposit match."""
    row = evm.mint_row(31337, LOGS['minted'], 1700000000)
    assert row['beldex_txid'] == (
        '3f1a9c2b7d4e5061728394a5b6c7d8e9f0112233445566778899aabbccddeeff')
    assert not row['beldex_txid'].startswith('0x')


def test_mint_row_keeps_the_output_index():
    row = evm.mint_row(31337, LOGS['minted'], 1700000000)
    assert row['output_index'] == 1
    assert row['amount'] == 5000000000


def test_mint_row_lowercases_the_recipient():
    """Addresses are stored lowercase so a search never misses on checksum casing."""
    row = evm.mint_row(31337, LOGS['minted'], 1700000000)
    assert row['to_addr'] == '0x70997970c51812dc3a010c7d01b50e0d17dc79c8'


def test_redeem_row_decodes_the_beldex_address():
    row = evm.redeem_row(31337, LOGS['redeemed'], 1700000000)
    assert row['beldex_addr'] == LOGS['_devnet_address']


def test_the_decoded_address_really_is_a_beldex_address():
    """The contract checks the encoding and checksum before it burns, so this must pass."""
    import cnbase58
    row = evm.redeem_row(31337, LOGS['redeemed'], 1700000000)
    parsed = cnbase58.parse_address(row['beldex_addr'])
    assert parsed is not None
    assert parsed['network'] == 'devnet'
    assert parsed['kind'] == 'standard'


def test_a_non_ascii_payload_is_kept_as_hex_not_dropped():
    """A burn that happened must still be shown, even if nothing can ever pay it."""
    log = dict(LOGS['redeemed'])
    log['args'] = dict(log['args'], beldexAddress='0xfffefdfc')
    row = evm.redeem_row(31337, log, 1700000000)
    assert row['beldex_addr'] == '0xfffefdfc'


def test_event_row_keeps_arguments_as_json():
    import json
    row = evm.event_row(31337, LOGS['paused'], 1700000000)
    assert row['name'] == 'Paused_'
    assert json.loads(row['args'])['by'].startswith('0x')


def test_pause_is_flagged_as_worth_noticing():
    assert 'Paused_' in evm.ALARMING_EVENTS
    assert 'Paused_' in evm.GOVERNANCE_EVENTS


def test_erc20_noise_is_not_indexed():
    """Transfer and Approval would dwarf the bridge's own events."""
    assert 'Transfer' not in evm.GOVERNANCE_EVENTS
    assert 'Approval' not in evm.GOVERNANCE_EVENTS


def test_openzeppelin_pause_duplicates_are_left_out():
    """The contract emits both Paused and Paused_; only its own is kept."""
    assert 'Paused' not in evm.GOVERNANCE_EVENTS


def test_every_governance_event_exists_in_the_abi():
    """A typo here would silently drop an event from the governance page."""
    names = {e['name'] for e in evm.ABI if e['type'] == 'event'}
    missing = [n for n in evm.GOVERNANCE_EVENTS if n not in names]
    assert missing == [], missing


def test_the_two_transfer_events_exist_in_the_abi():
    names = {e['name'] for e in evm.ABI if e['type'] == 'event'}
    assert evm.MINT_EVENT in names
    assert evm.REDEEM_EVENT in names


def test_every_alarming_event_is_also_indexed():
    assert evm.ALARMING_EVENTS <= set(evm.GOVERNANCE_EVENTS)
