# uwsgi entry point for devnet: load the network's settings and the operator's
# local_config.py, in that order, and only then the Flask app -- which reads no
# configuration of its own at import.
import config

config.load('devnet')

from explorer import app       # noqa: E402  (must follow config.load)
