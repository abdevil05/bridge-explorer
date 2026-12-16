"""Beldex testnet, bridging to BSC testnet (chain id 97)."""

import config

config.beldexd_rpc = 'ipc://beldexd/testnet.sock'
config.gateway = None

config.evm_chains = [
    {
        'chain_id': 97,
        'name': 'BSC testnet',
        'rpc': ['https://data-seed-prebsc-1-s1.binance.org:8545'],
        'contract': '',
        'deploy_block': 0,
        'confirmations': 12,
        'tx_url': 'https://testnet.bscscan.com/tx/{}',
        'address_url': 'https://testnet.bscscan.com/address/{}',
    },
]

config.beldex_explorer_url = 'https://testnet.beldex.dev'
config.database = '/var/lib/bridge-explorer/testnet.sqlite3'
