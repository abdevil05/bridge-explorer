# Beldex Bridge Explorer

A public explorer for the Beldex BDX ↔ wBDX bridge: paste any id from a transfer and see
where it is, with links to both chains, plus the bridge's reserves, caps and signing
committee.

It is a sister site to the [Beldex blockchain explorer](https://github.com/Beldex-Coin/beldex-explorer)
and is built the same way — Python 3, Flask, Jinja2 templates, one stylesheet, no JS
framework — with one difference that shapes everything else.

It does not merely resemble that explorer: `static/style.css` **is** that explorer's
stylesheet, copied verbatim from <https://explorer.beldex.io/static/style.css>, with the
bridge-only components appended below a marked line. Everything the two sites share --
the topbar and its network switch, the logo header and site-nav, panels, stat cards,
tables, buttons, the footer -- is therefore identical rather than similar, down to the
type sizes and the tracking, and an upstream change to the design system carries through
here by re-copying one file.

Only what the blockchain explorer has no concept of is ours: a transfer's state pill and
its four-step timeline, the cap meters and the reserves chart. Those are written in the
same idiom and reuse the same tokens.

The two display fonts are loaded from Google Fonts, exactly as the blockchain explorer
loads them. If you would rather a visitor's browser not reach Google at all, drop the two
`fonts.googleapis.com` links from `templates/_basic.html` and self-host the files; the
stylesheet already names a local monospace fallback for that case.

**The blockchain explorer is stateless. This one cannot be.** Every page the blockchain
explorer draws is one `beldexd` call away. A bridge transfer is not: joining a Beldex
deposit to the mint it caused, or a wBDX burn to the release that paid it, needs history
from two chains at once. So this repo is two processes:

| | |
|---|---|
| `indexer.py` | follows the bridge gateway on Beldex and the wBDX contract on each EVM chain into SQLite. The only writer. |
| `explorer.py` | the Flask app. Reads the index, plus a few live calls for things that must never be stale: caps, committee, whether the contract is paused. |

## What it shows

| Page | |
|---|---|
| `/` | status, BDX locked vs wBDX supply, today's cap use, current signer, latest transfers |
| `/search` | one box: Beldex txid, EVM tx hash, EVM address, Beldex address |
| `/deposit/<beldex_txid>[/<out_index>]` | a deposit → mint, as a timeline |
| `/redeem/<chain_id>/<evm_txid>/<log_index>` | a redeem → release, as a timeline |
| `/release/<beldex_txid>` | a gateway withdrawal and the burn it discharges |
| `/address/<evm_address>` | its mints, its redeems, its wBDX balance |
| `/beldex-address/<address>` | the redeems asking to be paid to it |
| `/reserves` | locked vs supply, the difference, caps, bonded backing, a history chart |
| `/committee` | committee, threshold, seats, queue, standby, rotation history |
| `/events` | governance and safety events on both chains, in time order |
| `/api/…` | the same data as JSON: `status`, `reserves`, `committee`, `events`, `transfers`, `transfer/…`, `address/…` |

Add `/1` to most entity pages for raw details, and `/autorefresh/<secs>` on the home page.

## What it deliberately does not show

A public explorer can only show what a public chain records. Three things it never will,
and the pages say so rather than returning an empty result:

- **Who sent a deposit.** Beldex inputs are private. There is no sender address on chain.
- **Who a release paid, from the Beldex side.** A release spends to one-time output keys.
  The destination address is public only because the EVM burn carried it in plaintext —
  which is why searching a Beldex address finds *redeems*, not Beldex outputs.
- **A deposit's destination before it is minted.** The routing memo naming the EVM chain
  and address is encrypted to the gateway's key. It becomes public when the mint lands.

The explorer also never asserts a committee signature. There is no observable "signed"
state between a confirmed deposit and the mint that follows it, so a waiting transfer is
reported as waiting, with a reason the chain supports — or with an honest "nothing is
blocking it; the committee has not submitted it yet" when nothing does.

## How a transfer is matched

Both directions match on the key the two chains already agreed on, never on an amount:

- **deposit → mint.** `Minted(to, amount, beldexTxid, outputIndex)` names the gateway
  output it discharges. `(beldexTxid, outputIndex)` is the contract's own replay key, so
  a match here means the contract will refuse a second mint. A Beldex tx may pay the
  gateway several times, and each output is a separate transfer.
- **redeem → release.** A gateway withdrawal carries a public `gateway_release_ref`
  of `{chain_id, evm_txid, log_index}`. Consensus requires one on every withdrawal from
  a `bridge_reserve` gateway, so there is no releasing without one. The transfer page also
  asks `gateway_release_ref_status` directly, and the daemon's answer wins over the index
  — it has the whole chain, the index only what it has scanned.

Amounts are checked against the match, never used to find it: two transfers may share one.
The join is computed at query time and never stored, so re-indexing can't leave a stale
link and a row arriving out of order needs no fixing up.

## Reorgs

Every row carries the hash of the block it came from. The indexer keeps hashes for its
**rewind window** — the last `config.reorg_depth` blocks, or down to the chain's finality
frontier, whichever reaches further back — and re-reads them each poll. At the first hash
that differs it deletes every row at or above that height and rewinds the cursor.

Two details matter:

- the window reaches *below* the declared frontier, so a reorg deeper than a chain's own
  finality claim is caught rather than silently believed;
- a hash is recorded for **every** block in the window, not only blocks that held
  something. A block with no bridge activity can be replaced by one that has some, and
  without its hash the cursor would already be past it.

Each poll's writes and its cursor move are one transaction, and every write is an upsert
on its natural key, so a crash, a restart and a re-scan are all the same thing: the index
has not seen those heights yet.

**Finality.** The Beldex frontier is `get_info.immutable_height`, the master-node
checkpoint height — the same gate `bridge/signer/src/beldex_watcher.rs` uses before it
will act on a deposit. A chain with too few master nodes to checkpoint reports none at
all; set `beldex_fallback_confirmations` to mirror the signer's own
`BRIDGE_SIGNER_BELDEX_CONFIRMATIONS` fallback there. A reported checkpoint always wins
over the fallback. On the EVM side the depth is each chain's `confirmations`, which
should match `bridge/signer/src/chain_registry.rs` (default 12) so the explorer never
calls a burn actionable before the signer would.

## Setup

```bash
git clone git@github.com:abdevil05/bridge-explorer.git
cd bridge-explorer
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

### Configuration

Same layout as the blockchain explorer:

| File | |
|---|---|
| `config.py` | defaults, with every setting documented |
| `networks/mainnet.py`, `networks/testnet.py`, `networks/devnet.py` | per-network settings |
| `local_config.py` | your overrides; imported last, git-ignored. See `local_config.py.example` |
| `mainnet.py`, `testnet.py`, `devnet.py` | uwsgi entry points: a network's settings, then the app |

Per network you need:

```python
config.beldexd_rpc = 'ipc://beldexd/mainnet.sock'   # or http://host:port
config.gateway     = 'gwB…'                         # None discovers the bridge_reserve one
config.evm_chains  = [{
    'chain_id': 56, 'name': 'BSC',
    'rpc': ['https://bsc-dataseed.binance.org'],
    'contract': '0x…', 'deploy_block': 12345678,
    'confirmations': 12,
    'tx_url': 'https://bscscan.com/tx/{}',
    'address_url': 'https://bscscan.com/address/{}',
}]
config.database = '/var/lib/bridge-explorer/mainnet.sqlite3'
```

`beldexd_rpc` picks its own transport: `http(s)://` uses `/json_rpc`, while `ipc://` and
`tcp://` use OxenMQ through `pylokimq`, as the blockchain explorer does. `pylokimq` is
built with `beldexd` rather than published to PyPI, so HTTP is the default; put its build
directory on `PYTHONPATH` to use LMQ.

Leaving `config.gateway` as `None` discovers the gateway carrying the `bridge_reserve`
flag. That is right for a devnet, where the id changes with every fresh chain. **Name it
explicitly on mainnet**: the flag is sticky, so a second flagged gateway could never be
un-flagged, and the explorer must not quietly follow the wrong one.

### Running

```bash
.venv/bin/python indexer.py  --network devnet -v     # the indexer; keep it running
.venv/bin/python explorer.py --network devnet        # the web app, on :5000
```

The indexer creates the database on first run. There is no migration machinery on
purpose: the index is a cache of two public chains, so a schema change is answered by
deleting the file and re-indexing from the deploy block, which costs minutes. A version
mismatch is refused rather than guessed at.

### Production

Like the blockchain explorer: uwsgi-emperor behind nginx or Apache, plus a systemd unit
for the indexer. See [`contrib/`](contrib/) for a uwsgi ini, an nginx site and the unit
file.

### Refreshing the contract ABI

`wbdx_abi.json` is a copy of the contract's ABI, vendored so the explorer needs no
foundry build. After a contract change:

```bash
cd ../bridge-contract && forge build
python3 -c "import json; json.dump(json.load(open('out/WrappedBDX.sol/WrappedBDX.json'))['abi'], open('../bridge-explorer/wbdx_abi.json','w'), indent=1)"
```

`tests/test_evm_decode.py` checks that every event the explorer indexes still exists in
the ABI, so a renamed event fails the tests rather than vanishing from the events page.

## Tests

```bash
.venv/bin/python -m pytest tests/ -q
```

They run without a devnet: the Beldex chain and the EVM chain are replaced by fakes that
replay recorded shapes. They cover matching in both directions, the reorg rewind, restart
behaviour, amount formatting, address decoding and the wait-reason logic — the parts that
fail silently rather than loudly.

## Layout

| | |
|---|---|
| `explorer.py` | the Flask app: routes, pages, JSON API |
| `indexer.py` | the indexer loop, reorg handling, reserve snapshots |
| `db.py` | schema, writes, and the joins the pages are built from |
| `matching.py` | where a transfer is and why it is waiting. Pure functions |
| `beldex_rpc.py` | `beldexd` over HTTP or OxenMQ, with the explorer's `FutureJSON` interface |
| `evm.py` | contract logs and state over web3 |
| `cnbase58.py` | CryptoNote base58, so a Beldex address is checked rather than guessed at |
| `fmt.py` | amounts, times, ids |
| `wbdx_abi.json` | the wBDX ABI, vendored |
