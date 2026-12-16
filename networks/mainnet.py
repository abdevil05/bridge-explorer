"""Beldex mainnet, bridging to BNB Smart Chain (chain id 56)."""

import config

config.beldexd_rpc = 'ipc://beldexd/mainnet.sock'

# Name the bridge gateway explicitly here.  Discovery (config.gateway = None) picks the
# gateway carrying the `bridge_reserve` flag, which is right on a devnet but is not a
# promise worth making on mainnet: the flag is sticky, so a second flagged gateway could
# never be un-flagged, and the explorer must not quietly follow the wrong one.
config.gateway = None   # 'gwB…'

config.evm_chains = [
    {
        'chain_id': 56,
        'name': 'BSC',
        'rpc': ['https://bsc-dataseed.binance.org'],
        'contract': '',             # the wBDX proxy, once it is deployed
        'deploy_block': 0,
        # Match bridge/signer/src/chain_registry.rs, so a transfer is never shown as
        # actionable before the signer treats it that way.
        'confirmations': 12,
        'tx_url': 'https://bscscan.com/tx/{}',
        'address_url': 'https://bscscan.com/address/{}',
    },
]

config.beldex_explorer_url = 'https://explorer.beldex.io'
config.database = '/var/lib/bridge-explorer/mainnet.sqlite3'
