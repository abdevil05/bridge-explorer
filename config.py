# Default configuration for the Beldex bridge explorer.
#
# To override a setting locally, put `config.whatever = ...` into `local_config.py`;
# changing it *here* will usually cause git conflicts.
#
# To override something specific to one network, put `config.whatever = ...` into
# `mainnet.py` / `testnet.py` / `devnet.py`, which are the uwsgi entry points.

# --- beldexd -----------------------------------------------------------------------
#
# Where beldexd answers RPC.  Two transports are supported, chosen by the scheme:
#
#   http://127.0.0.1:19191   -- the HTTP /json_rpc interface (works everywhere)
#   ipc:///path/beldexd.sock -- OxenMQ/LMQ, via pylokimq, like the Beldex explorer
#   tcp://127.0.0.1:5678     -- OxenMQ/LMQ over tcp
#
# LMQ needs `pylokimq`, which is not on PyPI; it is built with beldexd.  HTTP needs
# nothing, so it is the default.  Either way the explorer only ever issues read-only
# calls, so a restricted (public) RPC endpoint is enough.
beldexd_rpc = 'http://127.0.0.1:19191'

# --- the bridge gateway ------------------------------------------------------------
#
# The gwB… address (or 64-char hex id) of the gateway that holds the bridge reserve.
# Leave it None to discover it at startup: every gateway from `get_all_gateways` is
# checked with `get_gateway_info`, and the one carrying the `bridge_reserve` flag wins.
# Discovery is a convenience for devnets; name it explicitly in production so a second
# flagged gateway can never silently become "the bridge".
gateway = None

# --- the EVM chains ----------------------------------------------------------------
#
# One entry per chain that carries wBDX.  Set these per network; the list is empty here
# so that a misconfigured deployment indexes nothing rather than the wrong chain.
#
#   chain_id       EIP-155 chain id; must be in SUPPORTED_BRIDGE_CHAINS for this network
#   name           short label for the UI, e.g. 'BSC'
#   rpc            one URL, or a list tried in order
#   contract       the wBDX proxy address (0x…)
#   deploy_block   first block to scan; the contract's deployment block
#   confirmations  depth before a log is treated as final.  Match the signer's
#                  chain registry (bridge/signer/src/chain_registry.rs, default 12),
#                  so the explorer's "pending" matches the signer's.
#   tx_url         printf-style link to that chain's explorer, e.g.
#                  'https://bscscan.com/tx/{}'
#   address_url    likewise for an address
evm_chains = []

# --- indexer -----------------------------------------------------------------------

# Where the SQLite index lives.  The indexer writes it; the web app only reads.
database = 'bridge-explorer.sqlite3'

# Seconds between indexer polls of each chain.
poll_interval = 5

# How many blocks above the finality frontier to re-check for a reorg on every poll.
# Rows at or below the frontier (Beldex: get_info.immutable_height; EVM: tip minus the
# chain's `confirmations`) are never re-checked, because they cannot change.
reorg_depth = 64

# Blocks per `gateway_get_history` page, and blocks per `eth_getLogs` range.  The
# daemon caps its own scan at 10000 blocks; public EVM RPCs usually cap getLogs
# somewhere between 1000 and 10000.
beldex_scan_blocks = 1000
evm_scan_blocks = 2000

# How often to record a reserves snapshot for the history chart, in seconds.
reserve_snapshot_interval = 600

# --- Beldex side finality ----------------------------------------------------------
#
# Deposits are actionable once beldexd reports them at or below `immutable_height`,
# the master-node checkpoint frontier -- the same gate bridge/signer/src/beldex_watcher.rs
# uses.  A local devnet runs too few master nodes to ever checkpoint, so it reports no
# immutable_height at all; set this to mirror the signer's
# BRIDGE_SIGNER_BELDEX_CONFIRMATIONS fallback (frontier = top - n) on such a chain.
# None means strict checkpoint finality, which is what a real network wants.
beldex_fallback_confirmations = None

# --- display -----------------------------------------------------------------------

# Rows in the home page's transfer tables.
transfers_per_page = 20
max_transfers_per_page = 100

autorefresh_option = True

# The sibling blockchain explorer, for links to blocks, txs and master nodes.
beldex_explorer_url = 'https://explorer.beldex.io'

# URLs to the bridge explorer on the other networks.
mainnet_url = 'https://bridge.beldex.io'
testnet_url = ''
devnet_url = ''


# --- loading, in one order everywhere ------------------------------------------------

def load(network=None):
    """Apply a network's settings, then the operator's local overrides.

    The order is the point.  `local_config.py` is the last word -- it is where an
    operator puts the socket, the gateway and the contract for *their* deployment -- so
    it has to be applied after the network module, never before.  Both entry points go
    through here so neither can get that backwards:

      * `mainnet.py` and friends (uwsgi) import their network module and then the app,
        which calls this with no argument;
      * `indexer.py --network X` and `explorer.py --network X` call it with the name.

    In the second case `local_config` may already be imported, so it is reloaded rather
    than skipped: importing an imported module is a no-op and would silently leave the
    network's values on top.
    """
    import importlib
    import sys

    if network:
        importlib.import_module('networks.' + network)
    try:
        existing = sys.modules.get('local_config')
        if existing is not None:
            importlib.reload(existing)
        else:
            importlib.import_module('local_config')
    except ModuleNotFoundError:
        pass            # local_config.py is optional
