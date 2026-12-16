# uwsgi entry point for testnet: load the network's settings, then the Flask app.
import networks.testnet            # noqa: F401  (sets config.* values)
from explorer import app, config    # noqa: F401,E402
