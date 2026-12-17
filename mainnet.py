# uwsgi entry point for mainnet: load the network's settings and the operator's
# local_config.py, in that order, and only then the Flask app -- which reads no
# configuration of its own at import.
import config

config.load('mainnet')

from explorer import app       # noqa: E402  (must follow config.load)
