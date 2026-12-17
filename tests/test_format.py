"""Amounts, addresses and the small conversions between the two chains.

BDX and wBDX both have 9 decimals, so one formatter serves both; the tests pin that
down, because a silent 1e-9 slip is exactly the kind of thing that only shows up once
it has been summed over a reserve.
"""

import pytest

import cnbase58
import fmt


def test_one_bdx_is_a_billion_atomic_units():
    assert fmt.bdx(10**9) == '1 BDX'
    assert fmt.bdx(1) == '0.000000001 BDX'


def test_trailing_zeros_are_stripped_unless_asked_for():
    assert fmt.bdx(1500000000) == '1.5 BDX'
    assert fmt.bdx(10**9, fixed=True) == '1.000000000 BDX'


def test_rounding_to_fewer_decimals():
    assert fmt.bdx(1234567890, decimals=2) == '1.23 BDX'


def test_wbdx_carries_its_own_unit():
    """The same atomic units, a different name: the contract pins decimals() to 9."""
    assert fmt.wbdx(10**9) == '1 wBDX'
    assert fmt.wbdx(10**9, tag=False) == '1'


def test_zero_can_be_given_a_word():
    assert fmt.bdx(0, zero='none') == 'none'
    assert fmt.bdx(0) == '0 BDX'


def test_large_amounts_keep_full_precision():
    """50,000 BDX is the per-withdrawal maximum; it must not round."""
    assert fmt.bdx(50000 * 10**9) == '50,000 BDX'
    assert fmt.bdx(250000 * 10**9 - 1, decimals=9) == '249,999.999999999 BDX'


def test_hex_prefixing_is_reversible():
    bare = 'ab' * 32
    assert fmt.hex0x(bare) == '0x' + bare
    assert fmt.bare_hex('0x' + bare) == bare
    assert fmt.hex0x(fmt.hex0x(bare)) == '0x' + bare


def test_id_recognition_routes_a_search():
    assert fmt.is_beldex_txid('a' * 64)
    assert not fmt.is_beldex_txid('a' * 63)
    assert fmt.is_evm_tx('0x' + 'a' * 64)
    assert fmt.is_evm_address('0x' + 'a' * 40)
    assert not fmt.is_evm_address('a' * 40)          # must be 0x-prefixed
    assert not fmt.is_evm_tx('0x' + 'a' * 40)


def test_a_beldex_txid_and_an_unprefixed_evm_hash_look_alike():
    """Both are 64 hex characters, which is why the 0x prefix is required for EVM."""
    value = 'a' * 64
    assert fmt.is_beldex_txid(value)
    assert fmt.is_evm_tx(value)      # is_evm_tx tolerates a missing prefix...
    # ...so search must try the EVM lookup only for the 0x form.  The routing in
    # explorer.search checks is_evm_tx first but looks the value up before redirecting,
    # so an unprefixed hash falls through to the Beldex lookup.


def test_ellipsize_leaves_short_strings_alone():
    assert fmt.ellipsize('abc') == 'abc'
    assert fmt.ellipsize('a' * 40, 4, 4) == 'aaaa…aaaa'


def test_si_suffixes():
    assert fmt.si(999) == '999'
    assert fmt.si(1500) == '1.5k'
    assert fmt.si(2500000) == '2.5M'


# --- addresses ---------------------------------------------------------------------

DEVNET_GATEWAY = 'gwDJqcH27h1ZQvDmawUJBTTTo5JjicWnm4ur1e1EN8Rv2cBKG1aFdn'


def test_a_real_devnet_gateway_address_parses_to_its_id():
    """The address and the hex id are the same thing; both address every bridge RPC."""
    parsed = cnbase58.parse_address(DEVNET_GATEWAY)
    assert parsed['network'] == 'devnet'
    assert parsed['kind'] == 'gateway'
    assert parsed['gateway_id'] == (
        '9369e03a70c1c7e9ddbbc10afa9e34aef302136cfa1762108532abbcf92a64ac')


def test_a_mistyped_address_is_rejected_by_its_checksum():
    """Better to say 'not an address' than to look it up and report 'not found'."""
    broken = DEVNET_GATEWAY[:-1] + ('x' if DEVNET_GATEWAY[-1] != 'x' else 'y')
    assert cnbase58.parse_address(broken) is None
    assert not fmt.is_beldex_address(broken)


def test_a_non_canonical_encoding_is_rejected():
    """The contract refuses one too, so the explorer must agree with it."""
    assert cnbase58.parse_address('1' + DEVNET_GATEWAY) is None


def test_garbage_is_not_an_address():
    for value in ('', 'hello world', '0x' + 'a' * 40, 'a' * 64):
        assert not fmt.is_beldex_address(value), value


def test_base58_round_trips_at_every_block_boundary():
    """8 bytes make 11 characters; the final short block has its own fixed sizes."""
    import os
    for n in range(1, 40):
        raw = os.urandom(n)
        assert cnbase58.decode(cnbase58.encode(raw)) == raw, n


def test_gateway_and_wallet_addresses_are_told_apart():
    assert cnbase58.is_gateway_address(DEVNET_GATEWAY)
    assert fmt.beldex_address_kind(DEVNET_GATEWAY) == ('devnet', 'gateway')


def test_large_amounts_keep_every_digit():
    """A float cannot hold a mainnet-scale supply: 1.4e18 atomic needs more than 53 bits.

    The proof-of-reserves page compares the gateway balance against the wBDX supply, so a
    formatter that rounds the last digits away would hide exactly the discrepancy the
    page is there to show.
    """
    assert fmt.bdx(1_400_000_000 * 10**9 + 1, tag=False) == '1,400,000,000.000000001'
    assert fmt.bdx(2**63 - 1, tag=False) == '9,223,372,036.854775807'
    # Via float those print 9223372036.854776382 -- wrong from the 7th decimal -- and
    # 1400000000, which drops the one-atomic difference the page exists to surface.


def test_rounding_is_half_up_and_carries():
    assert fmt.bdx(1_499_999_999, decimals=0, tag=False) == '1'
    assert fmt.bdx(1_500_000_000, decimals=0, tag=False) == '2'
    assert fmt.bdx(999_999_999, decimals=2, tag=False) == '1'
    assert fmt.bdx(999_999_999, decimals=2, fixed=True, tag=False) == '1.00'


def test_negative_amounts_keep_their_sign():
    """The reserves difference is a subtraction, and can legitimately go negative."""
    assert fmt.bdx(-2_500_000_000, tag=False) == '-2.5'


def test_thousands_separators_appear_above_a_thousand_only():
    assert fmt.bdx(999 * 10**9, tag=False) == '999'
    assert fmt.bdx(1000 * 10**9, tag=False) == '1,000'


# --- duration: a configured threshold, not a measured age --------------------------------

@pytest.mark.parametrize('seconds,expected', [
    (3600, '1 hour'),
    (7200, '2 hours'),
    (60, '1 minute'),
    (1800, '30 minutes'),
    (86400, '1 day'),
    (7 * 86400, '7 days'),
    (5400, '90 minutes'),       # not a round hour: the larger round unit wins
    (None, ''),
])
def test_duration_reads_as_the_interval_someone_chose(seconds, expected):
    assert fmt.duration(seconds) == expected


def test_duration_falls_back_on_reltime_when_nothing_is_round():
    # 95 seconds is not a whole minute, hour or day, so it gets the approximate form
    # rather than a wrong round one.
    assert fmt.duration(95) == fmt.reltime(95, in_ago=False)
