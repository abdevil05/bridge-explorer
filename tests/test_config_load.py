"""Configuration is applied in one order: network module first, local_config.py last.

The order is the whole point of config.load, and it is easy to break from the outside --
an entry point that imports the app before the network module, or a module that loads
configuration at import time, silently inverts it.  When that happened the documented
local_config pattern

    config.evm_chains[0]['contract'] = '0x…'

indexed an empty list, because no network module had run yet to put a chain in it, and
the process died on import before `--network` was read.
"""

import sys

import pytest

import config


@pytest.fixture
def pristine_config():
    """config is a module of globals; put every one of them back afterwards."""
    saved = {k: v for k, v in vars(config).items() if not k.startswith('__')}
    sys.modules.pop('local_config', None)
    yield
    for k, v in saved.items():
        setattr(config, k, v)
    sys.modules.pop('local_config', None)


def _write_local_config(tmp_path, body):
    (tmp_path / 'local_config.py').write_text(body)


def test_local_config_is_applied_after_the_network_module(tmp_path, monkeypatch,
                                                          pristine_config):
    """The documented pattern needs the network's chain list to exist already."""
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_local_config(tmp_path,
                        "import config\n"
                        "config.evm_chains[0]['contract'] = '0xLOCAL'\n"
                        "config.database = 'from_local.sqlite3'\n")

    config.load('devnet')

    assert config.evm_chains[0]['contract'] == '0xLOCAL', \
        'local_config must be applied after the network module, not before'
    assert config.database == 'from_local.sqlite3'


def test_the_network_module_never_overwrites_local_config(tmp_path, monkeypatch,
                                                          pristine_config):
    """devnet.py sets beldexd_rpc; local_config's value has to survive it."""
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_local_config(tmp_path,
                        "import config\n"
                        "config.beldexd_rpc = 'http://127.0.0.1:29191'\n")

    config.load('devnet')
    assert config.beldexd_rpc == 'http://127.0.0.1:29191'

    # Loading twice, as a reimport of an already-imported local_config would, must not
    # let the network module's value come back on top.
    config.load('devnet')
    assert config.beldexd_rpc == 'http://127.0.0.1:29191'


def test_the_app_module_loads_no_configuration_of_its_own(pristine_config):
    """Importing explorer must not apply local_config: it does not know the network.

    This is what made the bug fatal rather than merely wrong -- the app applied
    local_config at import, before any entry point could say which network it was.
    """
    source = (open('explorer.py').read().split('app = flask.Flask')[0])
    assert 'config.load(' not in source, \
        'explorer.py must not load configuration at import time'
