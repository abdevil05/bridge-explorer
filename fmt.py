"""Formatting, shared by the templates and the JSON API.

BDX and wBDX both have 9 decimals -- the contract pins `decimals()` to 9 for exactly
that reason -- so one atomic unit means the same thing on both chains and a single
formatter serves both.
"""

from datetime import datetime, timedelta, timezone

ATOMIC = 10 ** 9


def bdx(atomic, tag=True, fixed=False, decimals=9, zero=None, unit='BDX'):
    """An atomic amount as a human one.

    tag      append the unit
    fixed    keep trailing zeros
    decimals how many decimal places to round to; 9 is full precision
    zero     show this instead when the amount is exactly zero
    unit     'BDX' or 'wBDX'
    """
    if atomic is None:
        return ''
    atomic = int(atomic)
    if atomic == 0 and zero:
        return zero

    # Integer arithmetic all the way down.  `atomic / 10**9` is a float, and a float
    # carries 53 bits: mainnet-scale amounts (the ~1.4e18 atomic of a full supply) lose
    # their last digits to it.  This page exists so two independently read numbers can be
    # compared, so the digits it prints have to be the digits the chain holds.
    sign = '-' if atomic < 0 else ''
    atomic = abs(atomic)

    decimals = max(0, min(9, int(decimals)))
    step = 10 ** (9 - decimals)             # round half-up to `decimals` places
    scaled = (atomic + step // 2) // step if step > 1 else atomic
    whole, frac = divmod(scaled, 10 ** decimals) if decimals else (scaled, 0)

    disp = '{:,}'.format(whole)             # thousands separators: 250,000 reads, 250000 does not
    if decimals:
        tail = '{:0{}d}'.format(frac, decimals)
        if not fixed:
            tail = tail.rstrip('0')
        if tail:
            disp += '.' + tail

    disp = sign + disp
    return disp + ' ' + unit if tag else disp


def wbdx(atomic, **kwargs):
    kwargs.setdefault('unit', 'wBDX')
    return bdx(atomic, **kwargs)


def percent(part, whole):
    if not whole:
        return 0.0
    return 100.0 * int(part) / int(whole)


def from_timestamp(value):
    if value is None:
        return None
    return datetime.fromtimestamp(int(value), tz=timezone.utc)


def ago(value):
    """How long ago, as '3d 04:12:07'.  Takes a unix time or a datetime."""
    if value is None:
        return ''
    if not isinstance(value, datetime):
        value = from_timestamp(value)
    delta = datetime.now(timezone.utc) - value
    disp = ''
    if delta.days < 0:
        delta = -delta
        disp += '-'
    if delta.days > 0:
        disp += '{}d '.format(delta.days)
    disp += '{:d}:{:02d}:{:02d}'.format(
        delta.seconds // 3600, delta.seconds // 60 % 60, delta.seconds % 60)
    return disp


def reltime(seconds, in_ago=True):
    """A rough duration: '4.2 minutes ago', 'in 3.1 hours'."""
    if seconds is None:
        return ''
    if isinstance(seconds, timedelta):
        seconds = seconds.days * 86400 + seconds.seconds
    past = False
    if seconds == 0:
        return 'now'
    if seconds < 0:
        seconds, past = -seconds, True

    if seconds < 90:
        delta = '{:.0f} seconds'.format(seconds)
    elif seconds < 90 * 60:
        delta = '{:.1f} minutes'.format(seconds / 60)
    elif seconds < 36 * 3600:
        delta = '{:.1f} hours'.format(seconds / 3600)
    else:
        delta = '{:.1f} days'.format(seconds / 86400)

    if not in_ago:
        return delta
    return delta + ' ago' if past else 'in ' + delta


def duration(seconds):
    """A configured interval in its roundest words: '1 hour', '30 minutes', '7 days'.

    `reltime` is for the age of a thing, where a tenth of a unit is informative; this is
    for a threshold someone chose, where '60.0 minutes' reads as a measurement rather
    than as the hour it is.  Falls back on reltime when the value is not a round one.
    """
    if seconds is None:
        return ''
    seconds = int(seconds)
    for unit, size in (('day', 86400), ('hour', 3600), ('minute', 60)):
        if seconds >= size and seconds % size == 0:
            n = seconds // size
            return '{} {}{}'.format(n, unit, '' if n == 1 else 's')
    return reltime(seconds, in_ago=False)


def format_datetime(value):
    if value is None:
        return ''
    if not isinstance(value, datetime):
        value = from_timestamp(value)
    return value.strftime('%Y-%m-%d %H:%M:%S UTC')


def ellipsize(s, leading=10, trailing=8, ellipsis='…'):
    s = str(s or '')
    if len(s) <= leading + trailing + 1:
        return s
    return s[:leading] + ellipsis + (s[-trailing:] if trailing else '')


def hex0x(s):
    """A 0x-prefixed lowercase hex string."""
    if not s:
        return s
    s = str(s).lower()
    return s if s.startswith('0x') else '0x' + s


def bare_hex(s):
    """Hex with no 0x prefix, as the Beldex side writes txids."""
    if not s:
        return s
    return str(s).lower().removeprefix('0x')


def si(value):
    """A number with an SI suffix: 1234567 -> '1.2M'."""
    if value is None:
        return ''
    value = float(value)
    for suffix in ('', 'k', 'M', 'G', 'T', 'P'):
        if abs(value) < 1000:
            break
        value /= 1000
    if abs(value) >= 100 or float(value).is_integer():
        return '{:.0f}{}'.format(value, suffix)
    return '{:.1f}{}'.format(value, suffix)


def is_evm_tx(value):
    v = str(value or '').strip().lower()
    if v.startswith('0x'):
        v = v[2:]
    return len(v) == 64 and all(c in '0123456789abcdef' for c in v)


def is_evm_address(value):
    v = str(value or '').strip().lower()
    if not v.startswith('0x'):
        return False
    v = v[2:]
    return len(v) == 40 and all(c in '0123456789abcdef' for c in v)


def is_beldex_txid(value):
    v = str(value or '').strip().lower()
    return len(v) == 64 and all(c in '0123456789abcdef' for c in v)


def is_beldex_address(value):
    """Whether this is a Beldex address: decoded and checksummed, not guessed at.

    The same check the contract makes before it burns, so the explorer and the contract
    agree on what can be paid.  See cnbase58.parse_address.
    """
    import cnbase58
    return cnbase58.parse_address(value) is not None


def is_gateway_address(value):
    import cnbase58
    return cnbase58.is_gateway_address(value)


def beldex_address_kind(value):
    """('devnet', 'gateway') and friends, or (None, None) if it is not an address."""
    import cnbase58
    parsed = cnbase58.parse_address(value)
    if parsed is None:
        return None, None
    return parsed['network'], parsed['kind']
