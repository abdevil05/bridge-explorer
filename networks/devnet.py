"""A local bridge devnet: beldexd plus anvil on chain id 31337.

These are the defaults `utils/local-devnet/bootstrap-bridge.sh` produces; it writes the
contract and gateway it created to `utils/local-devnet/devnet-bridge.env`, so point
`local_config.py` at those values rather than editing this file.
"""

import config

config.beldexd_rpc = 'http://127.0.0.1:19191'

# Discovery is right here: a devnet has one bridge gateway and its id changes with every
# fresh chain, so hard-coding it would mean editing a file after every bootstrap.
config.gateway = None

config.evm_chains = [
    {
        'chain_id': 31337,
        'name': 'devnet',
        'rpc': ['http://127.0.0.1:8545'],
        'contract': '',             # WBDX= from devnet-bridge.env
        'deploy_block': 0,
        # anvil mines on demand and never reorgs, so one confirmation is final.  Any
        # deeper and a devnet transfer would sit "confirming" until something else
        # happened to move the chain.
        'confirmations': 1,
        'tx_url': None,
        'address_url': None,
    },
]

# A devnet runs far too few master nodes to produce a checkpointing quorum, so beldexd
# never reports `immutable_height` and a strict reading would call no deposit final,
# ever.  The signer has the same problem and answers it with
# BRIDGE_SIGNER_BELDEX_CONFIRMATIONS; mirror that number here so the explorer and the
# signer agree on when a deposit is actionable.
config.beldex_fallback_confirmations = 3

config.beldex_explorer_url = ''
config.database = 'devnet.sqlite3'
config.reserve_snapshot_interval = 60
