"""CryptoNote base58, so a Beldex address can be checked rather than guessed at.

The explorer needs this in two places: to route a search box entry to the right lookup,
and to tell a user that the address in a `RedeemToNative` event really is a Beldex
address of this network.  The contract does the same check on chain before it burns
anything (`isRedeemableAddress`), so doing it here means the explorer agrees with the
contract about what can be paid.

CryptoNote base58 is not Bitcoin's: the bytes are encoded in blocks of 8, each block
becoming 11 characters, with a fixed table for the shorter final block.  The checksum
is the first four bytes of Keccak-256 over everything before it -- the original Keccak
padding, not SHA3-256, which is why this uses eth_hash rather than hashlib.
"""

from eth_hash.auto import keccak

ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
_INDEX = {c: i for i, c in enumerate(ALPHABET)}

FULL_BLOCK_SIZE = 8
FULL_ENCODED_BLOCK_SIZE = 11
# How many bytes an encoded block of each length decodes to.  -1 marks a length no
# valid encoding produces.
ENCODED_BLOCK_SIZES = [0, 2, 3, 5, 6, 7, 9, 10, 11]
_DECODED_SIZE = {size: i for i, size in enumerate(ENCODED_BLOCK_SIZES)}

# The address prefixes of each Beldex network, from src/cryptonote_config.h.
NETWORK_PREFIXES = {
    0xd1: ('mainnet', 'standard'),
    0x131: ('mainnet', 'integrated'),
    0x11d1: ('mainnet', 'subaddress'),
    53: ('testnet', 'standard'),
    54: ('testnet', 'integrated'),
    63: ('testnet', 'subaddress'),
    24: ('devnet', 'standard'),
    25: ('devnet', 'integrated'),
    36: ('devnet', 'subaddress'),
    0x606e: ('mainnet', 'gateway'),
    0x9276e: ('mainnet', 'integrated gateway'),
    0xf63ee: ('testnet', 'gateway'),
    0x11276e: ('testnet', 'integrated gateway'),
    0x60ee: ('devnet', 'gateway'),
    0xa276e: ('devnet', 'integrated gateway'),
}


def _decode_block(chunk):
    """One encoded block to its bytes, or None if it is not a valid block."""
    out_size = _DECODED_SIZE.get(len(chunk))
    if out_size is None:
        return None
    value = 0
    for c in chunk:
        digit = _INDEX.get(c)
        if digit is None:
            return None
        value = value * 58 + digit
    if value >= 1 << (8 * out_size):
        return None            # overflows the block it claims to fill
    return value.to_bytes(out_size, 'big')


def _encode_block(chunk):
    value = int.from_bytes(chunk, 'big')
    size = ENCODED_BLOCK_SIZES[len(chunk)]
    out = ['1'] * size
    i = size - 1
    while value:
        value, rem = divmod(value, 58)
        out[i] = ALPHABET[rem]
        i -= 1
    return ''.join(out)


def decode(text):
    """base58 text to bytes, or None if it is not valid CryptoNote base58."""
    if not text:
        return None
    full, rem = divmod(len(text), FULL_ENCODED_BLOCK_SIZE)
    out = bytearray()
    for i in range(full):
        block = _decode_block(text[i * FULL_ENCODED_BLOCK_SIZE:
                                   (i + 1) * FULL_ENCODED_BLOCK_SIZE])
        if block is None:
            return None
        out += block
    if rem:
        block = _decode_block(text[full * FULL_ENCODED_BLOCK_SIZE:])
        if block is None:
            return None
        out += block
    return bytes(out)


def encode(data):
    out = []
    full, rem = divmod(len(data), FULL_BLOCK_SIZE)
    for i in range(full):
        out.append(_encode_block(data[i * FULL_BLOCK_SIZE:(i + 1) * FULL_BLOCK_SIZE]))
    if rem:
        out.append(_encode_block(data[full * FULL_BLOCK_SIZE:]))
    return ''.join(out)


def _read_varint(data):
    """A CryptoNote varint from the front of `data`: (value, bytes consumed)."""
    value = 0
    shift = 0
    for i, byte in enumerate(data):
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value, i + 1
        shift += 7
        if shift > 63:
            return None, 0
    return None, 0


def parse_address(text):
    """What a base58 address is, or None if it is not one.

    Returns {'prefix', 'network', 'kind', 'spend_key', 'view_key'}.  The checksum is
    verified: an address that fails it is not an address, and saying so beats looking it
    up and reporting "not found".
    """
    text = (text or '').strip()
    raw = decode(text)
    # The shortest thing this can be is a gateway address: a one-byte prefix varint, a
    # 32-byte id and a 4-byte checksum.
    if raw is None or len(raw) < 1 + 32 + 4:
        return None
    body, checksum = raw[:-4], raw[-4:]
    if keccak(body)[:4] != checksum:
        return None
    prefix, used = _read_varint(body)
    if prefix is None:
        return None
    rest = body[used:]
    network, kind = NETWORK_PREFIXES.get(prefix, (None, None))

    # A wallet address carries two 32-byte keys, spend then view; an integrated one adds
    # an 8-byte payment id, which the release builder drops, so it is reported but given
    # no special meaning.  A gateway address carries one key instead: the 32-byte gateway
    # id that `get_gateway_info` and `bridge_get_reserves` take.
    gateway = bool(kind and 'gateway' in kind)
    if gateway:
        if len(rest) != 32 and len(rest) != 40:
            return None
    elif len(rest) < 64:
        return None

    # Re-encoding must give back exactly the text: an address that merely decodes is not
    # canonical, and the contract refuses a non-canonical encoding too.
    if encode(raw) != text:
        return None

    out = {'prefix': prefix, 'network': network, 'kind': kind}
    if gateway:
        out['gateway_id'] = rest[:32].hex()
        out['payment_id'] = rest[32:40].hex() if len(rest) >= 40 else None
    else:
        out['spend_key'] = rest[:32].hex()
        out['view_key'] = rest[32:64].hex()
        out['payment_id'] = rest[64:72].hex() if len(rest) >= 72 else None
    return out


def is_address(text, network=None):
    """Whether `text` is a Beldex address, optionally of one network."""
    parsed = parse_address(text)
    if parsed is None:
        return False
    if network is not None and parsed['network'] != network:
        return False
    return True


def is_gateway_address(text):
    parsed = parse_address(text)
    return bool(parsed and parsed['kind'] and 'gateway' in parsed['kind'])
