# uwsgi entry point for mainnet: load the network's settings, then the Flask app.
import networks.mainnet            # noqa: F401  (sets config.* values)
from explorer import app, config    # noqa: F401,E402
