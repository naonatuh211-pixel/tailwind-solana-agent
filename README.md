# 🌬️ Tailwind — the self-accountable Solana momentum agent

**Track: Long Tail — AI Agents with CoinGecko Data (Superteam × CoinGecko)**

Tailwind is an autonomous agent that ranks Solana's long-tail tokens by
**momentum — the rate of change, never the level** — commits its top picks
to a paper portfolio, publishes a plain-language decision journal, and
**grades itself against simply holding SOL**. In public. Win or lose.

Most agents ask you to trust them. Tailwind's answer to the track's lens —
*"does it act reliably on its own, and are its answers grounded in data?"* —
is a **tamper-evident track record**: every decision is hash-chained to the
raw CoinGecko snapshot that caused it, *before* its outcome is known.
Don't trust the agent. Verify it:

```bash
python3 agent.py --verify
# journal entries: N
# CHAIN VERIFIED — every entry, hash link and snapshot checks out.
```

## Run it (30 seconds, zero installs)

Requires only Python 3 — no packages, no API key, no wallet.

```bash
python3 agent.py            # one live cycle: fetch → score → verify → decide → journal
python3 agent.py --loop     # keep cycling every 15 minutes
python3 agent.py --verify   # recompute the whole hash chain yourself
python3 agent.py --dashboard  # re-render dashboard/index.html
python3 agent.py --selftest   # offline fixture tests
```

Then open `dashboard/index.html`. Every data screen carries
"Data by Coingecko API" attribution.

![Tailwind dashboard — accountability header and current picks](screenshots/dashboard-top.png)
![Full dashboard](screenshots/dashboard-full.png)

Optional: set `COINGECKO_API_KEY` (e.g. the hackathon's complimentary
Analyst key) and the agent uses the Pro API host with higher limits. Keys
are read from the environment only — never committed.

## How it works

1. **Research (CoinGecko, core).** Each cycle pulls the Solana-ecosystem
   market universe from the CoinGecko API: price, market cap, 24h volume,
   1h/24h/7d price changes for ~250 tokens, plus SOL as the benchmark.
2. **Monitor.** Every cycle's raw universe response is snapshotted to
   `data/snapshots/`, so the agent builds its *own* time series and can
   measure **acceleration** (volume vs its own recent median), not just
   one-off levels.
3. **Decide (deterministic — no LLM anywhere near a decision).**
   Score = multi-window momentum (1h/24h/7d), each window passed through a
   saturating transform so a single parabolic print cannot dominate,
   divided by 24h range (volatility), with bounded turnover and
   volume-acceleration terms. Every score decomposes into printed
   components on the pick card. Stablecoins and pegged assets are
   excluded by construction (list + a peg-signature guard).
4. **Gate (CoinGecko onchain data).** Top candidates must clear a
   liquidity gate: aggregate reserves of their top Solana pools
   (GeckoTerminal — CoinGecko's onchain API) ≥ $50k, so a pick is
   actually exitable.
5. **Verify on Solana (read-only).** For each candidate the agent reads
   the token's mint account via public Solana RPC (`getAccountInfo`,
   jsonParsed): **mint authority** and **freeze authority** (an active
   freeze authority is a hard reject — holders can be frozen), and, for
   Solana-native tokens only, total supply compared total-vs-total
   against CoinGecko's figure. No wallet, no signatures, no transactions.
6. **Act.** The agent rebalances a $10,000 paper portfolio into its top
   5 picks (equal weight) and writes the decision — with a plain-language
   reason generated from the actual numbers — into the journal.
7. **Grade itself.** The dashboard leads with the accountability ledger:
   portfolio vs SOL buy-and-hold over the identical window, closed-pick
   hit-rate vs SOL, max transparency when it's behind (it prints that in
   red, at the top, itself).

## The tamper-evident journal

`data/journal.jsonl` — one JSON entry per cycle. Each entry contains the
picks, full score decompositions, reasons, actions, portfolio and
benchmark values, and:

- `snapshot_sha256` — SHA-256 of the raw CoinGecko response file that
  caused the decisions (kept in `data/snapshots/`),
- `prev_hash` / `hash` — a hash chain: `hash = SHA-256(prev_hash ‖
  canonical entry ‖ snapshot hash)`,
- `data/anchor.json` — the current chain head, rewritten each cycle so
  this public repo's history externally witnesses each cycle's
  pre-commitment.

Rewrite any past decision and `--verify` fails. The live record in this
repo started on **6 Dec 2026** and accrues real cycles through the
submission window — it is a forward record, not a screenshot of one.

*Method note:* cycle 1 ran scoring v1; from cycle 2 the saturating
transform and native-only supply comparison (v2) apply. The journal was
**not** rewritten — the change is recorded here and in the entries'
`method` field, which is rather the point of the product.

*Production upgrade path (documented, not enabled):* the same chain head
can be anchored in a Solana Memo transaction each cycle for
chain-native timestamping. This build is read-only by design; the git
history of this repo serves as the external witness.

## Backtest (read the label)

```bash
python3 agent.py --fetch-history   # reconstruct ~60 days from CoinGecko history
python3 agent.py --replay          # run the strategy over it
```

`--replay` is a **backtest over reconstructed history — not the live
record.** It carries survivorship bias (today's universe excludes dead
tokens), approximates historical market cap as price × today's supply,
and cannot apply the liquidity/on-chain gates historically. Results live
in `history/BACKTEST.md` with the caveats attached. The live,
hash-chained journal above is the track record; the backtest only shows
the strategy's behaviour in a (brutal, down-only) historical window.

## How this uses the sponsors

- **CoinGecko API** is the product's sensory system: the market universe,
  momentum windows, and history (REST), plus pool reserves via
  GeckoTerminal. The agent caches aggressively and backs off on 429s —
  it is built to run politely on the free tier and faster with the
  Analyst plan.
- **Solana** is the verification layer: read-only mainnet RPC mint data
  (authorities, supply) grounds every pick in on-chain fact, and SOL is
  the benchmark the agent must beat or confess to.

## Files

```
agent.py            the whole agent (stdlib only)
dashboard/          generated live dashboard
data/               snapshots, journal.jsonl, portfolio, anchor, caches
history/            backtest series + BACKTEST.md (labelled, see above)
docs/               (in the build workspace) rules + concept + critiques
```

## Honesty notes

Paper portfolio only — no real money, no trading, no financial advice.
Momentum strategies lose money in many regimes; Tailwind's job is not to
hide that but to make it impossible to hide. If the ledger above shows
the agent behind SOL, that is the product working as intended.

MIT licensed.
