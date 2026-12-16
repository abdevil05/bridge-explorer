"""Per-network settings.

One module per network, each setting `config.*` values and nothing else: the indexer
and the web app both import them, and neither wants the other's dependencies dragged
in.  The uwsgi entry points are `mainnet.py` / `testnet.py` / `devnet.py` at the top
level, which import one of these and then the Flask app.
"""
