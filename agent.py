#!/usr/bin/env python3
"""
TAILWIND — the self-accountable Solana momentum agent.

Ranks Solana's long-tail tokens by momentum (rate of change, never level),
commits its top picks to a paper portfolio, publishes a plain-language
decision journal, and grades itself against simply holding SOL.

Every journal entry is hash-chained to the previous one and to the raw
CoinGecko snapshot that caused it, so the track record is tamper-evident:
run `python3 agent.py --verify` and recompute the whole chain yourself.

Zero dependencies (Python 3 standard library only). Keyless: runs on the
public CoinGecko API, the GeckoTerminal API, and read-only Solana RPC.
No wallet, no transactions, no trading — the agent's "actions" are its
published decisions and its paper portfolio.

Data by Coingecko API.
"""

import argparse
import hashlib
import html
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
CACHE = os.path.join(DATA, "cache")
SNAPSHOTS = os.path.join(DATA, "snapshots")
HISTORY = os.path.join(ROOT, "history")
DASHBOARD = os.path.join(ROOT, "dashboard", "index.html")
JOURNAL = os.path.join(DATA, "journal.jsonl")
PORTFOLIO_F = os.path.join(DATA, "portfolio.json")
ANCHOR_F = os.path.join(DATA, "anchor.json")
MINTS_F = os.path.join(DATA, "mints.json")

CG_KEY = os.environ.get("COINGECKO_API_KEY", "").strip()
CG_BASE = "https://pro-api.coingecko.com/api/v3" if CG_KEY else "https://api.coingecko.com/api/v3"
GT_BASE = "https://api.geckoterminal.com/api/v2"
SOLANA_RPC = os.environ.get("SOLANA_RPC", "https://api.mainnet-beta.solana.com")

START_CAPITAL = 10_000.0
TOP_N = 5                     # picks per cycle
MIN_MARKET_CAP = 5_000_000    # universe filter
MIN_VOLUME_24H = 250_000      # universe filter
MIN_POOL_RESERVE = 50_000     # liquidity gate: top-3 pools aggregate, USD
SUPPLY_TOLERANCE = 0.05       # 5% total-supply mismatch tolerance
CANDIDATE_CHECKS = 10         # how many top scorers get pool/onchain checks

# Not pickable: stablecoins, wrapped majors, the benchmark itself.
EXCLUDE_IDS = {
    "solana", "tether", "usd-coin", "dai", "ethena-usde", "paypal-usd",
    "wrapped-bitcoin", "weth", "wrapped-solana", "coinbase-wrapped-btc",
    "first-digital-usd", "true-usd", "usds", "frax", "liquity-usd",
    "wrapped-eeth", "staked-ether", "rocket-pool-eth", "lido-staked-sol",
    "marinade-staked-sol", "jito-staked-sol", "wrapped-steth",
    "euro-coin", "sofiusd", "mountain-protocol-usdm", "usual-usd",
    "ondo-us-dollar-yield", "blackrock-usd-institutional-digital-liquidity-fund",
}

UA = {"User-Agent": "tailwind-agent/1.0 (+https://github.com/)",
      "Accept": "application/json"}


def utcnow():
    return datetime.now(timezone.utc)


def iso(ts=None):
    return (ts or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# HTTP with disk cache + backoff (public APIs rate-limit; be a good citizen)
# --------------------------------------------------------------------------

def _cache_path(url):
    return os.path.join(CACHE, hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")


def http_json(url, ttl=0, method="GET", payload=None, headers=None, quiet=False):
    """GET/POST JSON with optional disk-cache TTL (seconds) and 429 backoff."""
    os.makedirs(CACHE, exist_ok=True)
    path = _cache_path(url + (json.dumps(payload, sort_keys=True) if payload else ""))
    if ttl > 0 and os.path.exists(path) and (time.time() - os.path.getmtime(path)) < ttl:
        with open(path) as f:
            return json.load(f)
    hdrs = dict(UA)
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    last_err = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=40) as r:
                out = json.load(r)
            with open(path, "w") as f:
                json.dump(out, f)
            return out
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 or e.code >= 500:
                time.sleep(2.5 * (attempt + 1))
                continue
            raise
        except Exception as e:  # network hiccup — back off and retry
            last_err = e
            time.sleep(2.0 * (attempt + 1))
    if not quiet:
        print(f"  ! fetch failed after retries: {url} ({last_err})", file=sys.stderr)
    return None


# --------------------------------------------------------------------------
# Data fetchers
# --------------------------------------------------------------------------

def fetch_universe():
    """One CoinGecko call: the Solana-ecosystem market universe."""
    url = (f"{CG_BASE}/coins/markets?vs_currency=usd&category=solana-ecosystem"
           f"&order=market_cap_desc&per_page=250&page=1"
           f"&price_change_percentage=1h,24h,7d&sparkline=false")
    hdr = {"x-cg-pro-api-key": CG_KEY} if CG_KEY else None
    rows = http_json(url, ttl=0, headers=hdr)
    if not rows:
        raise RuntimeError("CoinGecko markets fetch failed")
    return rows


def fetch_mint(cg_id):
    """(mint, is_native) for a CoinGecko id, cached forever.

    is_native = the token's home chain is Solana (asset_platform_id). For
    bridged tokens the Solana mint holds only the bridged float, so a
    total-supply comparison against CoinGecko's global figure is
    meaningless and must be skipped.
    """
    mints = {}
    if os.path.exists(MINTS_F):
        with open(MINTS_F) as f:
            mints = json.load(f)
    if cg_id in mints and isinstance(mints[cg_id], dict):
        return mints[cg_id].get("m"), bool(mints[cg_id].get("n"))
    hdr = {"x-cg-pro-api-key": CG_KEY} if CG_KEY else None
    d = http_json(f"{CG_BASE}/coins/{cg_id}?localization=false&tickers=false"
                  f"&market_data=false&community_data=false&developer_data=false",
                  ttl=0, headers=hdr, quiet=True)
    mint, native = None, False
    if d:
        mint = (d.get("platforms") or {}).get("solana") or None
        native = d.get("asset_platform_id") == "solana"
    mints[cg_id] = {"m": mint, "n": native}
    with open(MINTS_F, "w") as f:
        json.dump(mints, f, indent=1)
    time.sleep(1.2)  # be gentle with the public API
    return mint, native


def fetch_pool_reserve(mint):
    """Aggregate reserve (USD) of the token's top-3 Solana pools (GeckoTerminal)."""
    d = http_json(f"{GT_BASE}/networks/solana/tokens/{mint}/pools?page=1",
                  ttl=900, quiet=True)
    if not d or not d.get("data"):
        return None
    reserves = []
    for p in d["data"][:3]:
        try:
            reserves.append(float(p["attributes"]["reserve_in_usd"]))
        except (KeyError, TypeError, ValueError):
            pass
    time.sleep(0.6)
    return sum(reserves) if reserves else None


def fetch_mint_info(mint):
    """Read-only Solana RPC: parsed mint account (supply, authorities)."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
               "params": [mint, {"encoding": "jsonParsed"}]}
    d = http_json(SOLANA_RPC, ttl=300, method="POST", payload=payload, quiet=True)
    try:
        info = d["result"]["value"]["data"]["parsed"]["info"]
        supply = int(info["supply"]) / (10 ** int(info["decimals"]))
        return {"supply": supply, "decimals": int(info["decimals"]),
                "mint_authority": info.get("mintAuthority"),
                "freeze_authority": info.get("freezeAuthority")}
    except Exception:
        return None


# --------------------------------------------------------------------------
# Snapshot history (the agent builds its own time series)
# --------------------------------------------------------------------------

def past_volumes(token_id, limit=12):
    """24h volumes of this token from our own earlier snapshots, oldest first."""
    vols = []
    if not os.path.isdir(SNAPSHOTS):
        return vols
    files = sorted(os.listdir(SNAPSHOTS))[-limit:]
    for fn in files:
        try:
            with open(os.path.join(SNAPSHOTS, fn)) as f:
                snap = json.load(f)
            for row in snap["universe"]:
                if row["id"] == token_id and row.get("total_volume"):
                    vols.append(float(row["total_volume"]))
        except Exception:
            pass
    return vols


# --------------------------------------------------------------------------
# Scoring — deterministic, decomposed, rate-of-change only
# --------------------------------------------------------------------------

def score_token(row, hist_vols):
    price = row.get("current_price") or 0.0
    m1 = row.get("price_change_percentage_1h_in_currency")
    m24 = row.get("price_change_percentage_24h_in_currency")
    m7 = row.get("price_change_percentage_7d_in_currency")
    if price <= 0 or m24 is None or m7 is None:
        return None
    m1 = m1 if m1 is not None else 0.0
    high, low = row.get("high_24h") or price, row.get("low_24h") or price
    range24 = max(0.0, (high - low) / price) if price else 0.0
    vol = float(row.get("total_volume") or 0)
    mcap = float(row.get("market_cap") or 0)
    turnover = (vol / mcap) if mcap else 0.0
    if len(hist_vols) >= 3:
        med = statistics.median(hist_vols)
        vol_accel = (vol / med) if med > 0 else 1.0
    else:
        vol_accel = 1.0  # not enough of our own history yet — neutral
    # Saturating transform: a single parabolic print (e.g. +600% in 7d) must
    # inform the ranking, not swamp it. sat(x) is monotone, bounded at ±50.
    def sat(x):
        return x * 50.0 / (50.0 + abs(x))
    momentum_raw = 0.45 * sat(m24) + 0.35 * sat(m7) + 0.20 * sat(m1)
    vol_adj = momentum_raw / (1.0 + range24)
    turnover_bonus = min(0.5, turnover) * 2.0          # bounded 0..1
    accel_bonus = max(-0.5, min(1.0, (vol_accel - 1.0)))  # bounded -0.5..1
    score = vol_adj * (1.0 + 0.25 * turnover_bonus + 0.25 * accel_bonus)
    return {"id": row["id"], "symbol": (row.get("symbol") or "?").upper(),
            "name": row.get("name") or row["id"], "price": price,
            "market_cap": mcap, "volume_24h": vol,
            "m1": m1, "m24": m24, "m7": m7, "range24": range24,
            "turnover": turnover, "vol_accel": vol_accel,
            "momentum_raw": momentum_raw, "score": score,
            "total_supply_cg": row.get("total_supply")}


def passes_universe_filter(row):
    if row["id"] in EXCLUDE_IDS:
        return False
    if not ((row.get("market_cap") or 0) >= MIN_MARKET_CAP
            and (row.get("total_volume") or 0) >= MIN_VOLUME_24H
            and (row.get("current_price") or 0) > 0):
        return False
    # Pegged-asset guard: near-zero weekly drift AND near-zero daily range
    # is a stablecoin's signature, whatever its listing name. A momentum
    # agent has no business holding a peg.
    price = row.get("current_price") or 0
    m7 = row.get("price_change_percentage_7d_in_currency")
    high, low = row.get("high_24h") or price, row.get("low_24h") or price
    rng = ((high - low) / price) if price else 0
    if m7 is not None and abs(m7) < 1.0 and rng < 0.01:
        return False
    return True


# --------------------------------------------------------------------------
# Candidate checks: liquidity gate + on-chain verification (read-only)
# --------------------------------------------------------------------------

def check_candidate(sc):
    """Enrich a scored candidate with pool liquidity + mint facts. Sets gates."""
    out = dict(sc)
    out["mint"], out["native"] = fetch_mint(sc["id"])
    out["pool_reserve"] = None
    out["mint_info"] = None
    out["flags"] = []
    out["rejected"] = None
    if out["mint"]:
        out["pool_reserve"] = fetch_pool_reserve(out["mint"])
        out["mint_info"] = fetch_mint_info(out["mint"])
    if out["pool_reserve"] is not None:
        if out["pool_reserve"] < MIN_POOL_RESERVE:
            out["rejected"] = (f"liquidity gate: top pools hold only "
                               f"${out['pool_reserve']:,.0f} (< ${MIN_POOL_RESERVE:,})")
    else:
        out["flags"].append("liquidity unverified (no pool data)")
    mi = out["mint_info"]
    if mi:
        if mi["freeze_authority"]:
            out["rejected"] = "freeze authority active — holders can be frozen; not pickable"
        if mi["mint_authority"]:
            out["flags"].append("mint authority active (supply can be inflated)")
            out["score"] *= 0.85
        cg_total = sc.get("total_supply_cg")
        if cg_total and out.get("native"):
            # total-vs-total, native mints only (see fetch_mint)
            diff = abs(mi["supply"] - cg_total) / cg_total
            out["supply_diff"] = diff
            if diff > SUPPLY_TOLERANCE:
                out["flags"].append(
                    f"on-chain total supply differs from CoinGecko's by {diff:.1%}")
    return out


# --------------------------------------------------------------------------
# Plain-language reasons — generated from the numbers, nothing invented
# --------------------------------------------------------------------------

def _pct(x):
    return f"{x:+.1f}%"


def reason_for(c):
    parts = []
    agree = sum(1 for m in (c["m1"], c["m24"], c["m7"]) if m > 0)
    if agree == 3:
        parts.append(f"Momentum is positive on all three windows "
                     f"(1h {_pct(c['m1'])}, 24h {_pct(c['m24'])}, 7d {_pct(c['m7'])})")
    elif agree == 0:
        parts.append(f"Momentum is negative on all three windows "
                     f"(24h {_pct(c['m24'])}, 7d {_pct(c['m7'])}); it ranks here "
                     f"only because the rest of the universe is weaker")
    else:
        parts.append(f"Momentum is mixed but net positive "
                     f"(1h {_pct(c['m1'])}, 24h {_pct(c['m24'])}, 7d {_pct(c['m7'])})")
    if c["vol_accel"] >= 1.3:
        parts.append(f"trading volume is running {c['vol_accel']:.1f}× its own "
                     f"recent median pace — the move is accelerating, not just large")
    elif c["vol_accel"] <= 0.7 and c["vol_accel"] != 1.0:
        parts.append(f"volume is fading ({c['vol_accel']:.1f}× its recent median), "
                     f"which caps conviction")
    parts.append(f"24h turnover is {c['turnover']:.1%} of market cap")
    if c.get("pool_reserve"):
        parts.append(f"top pools hold ${c['pool_reserve']:,.0f} of reserves, "
                     f"so the position is exitable")
    if c.get("mint_info"):
        mi = c["mint_info"]
        auth = []
        auth.append("mint authority renounced" if not mi["mint_authority"]
                    else "mint authority still active")
        auth.append("no freeze authority" if not mi["freeze_authority"]
                    else "freeze authority present")
        parts.append("on-chain check: " + ", ".join(auth))
        if c.get("supply_diff") is not None and c["supply_diff"] <= SUPPLY_TOLERANCE:
            parts.append("on-chain total supply matches CoinGecko's")
    return ". ".join(parts) + "."


# --------------------------------------------------------------------------
# Portfolio + hash-chained journal
# --------------------------------------------------------------------------

def load_portfolio():
    if os.path.exists(PORTFOLIO_F):
        with open(PORTFOLIO_F) as f:
            return json.load(f)
    return None


def save_portfolio(pf):
    with open(PORTFOLIO_F, "w") as f:
        json.dump(pf, f, indent=1)


def journal_entries():
    out = []
    if os.path.exists(JOURNAL):
        with open(JOURNAL) as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
    return out


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def entry_hash(prev_hash, entry_body, snapshot_hash):
    h = hashlib.sha256()
    h.update(prev_hash.encode())
    h.update(canonical(entry_body).encode())
    h.update(snapshot_hash.encode())
    return h.hexdigest()


def append_journal(entry_body, snapshot_hash):
    entries = journal_entries()
    prev = entries[-1]["hash"] if entries else "GENESIS"
    body = dict(entry_body)
    body["prev_hash"] = prev
    h = entry_hash(prev, body, snapshot_hash)
    body["snapshot_sha256"] = snapshot_hash
    body["hash"] = h
    with open(JOURNAL, "a") as f:
        f.write(json.dumps(body, sort_keys=True) + "\n")
    with open(ANCHOR_F, "w") as f:
        json.dump({"chain_head": h, "entries": len(entries) + 1,
                   "updated": iso()}, f, indent=1)
    return body


def verify_chain():
    """Recompute every link. Returns (ok, problems, n_entries)."""
    problems = []
    entries = journal_entries()
    prev = "GENESIS"
    for i, e in enumerate(entries):
        body = {k: v for k, v in e.items() if k not in ("hash", "snapshot_sha256")}
        expect = entry_hash(prev, body, e["snapshot_sha256"])
        if e.get("prev_hash") != prev:
            problems.append(f"entry {i}: prev_hash mismatch")
        if expect != e.get("hash"):
            problems.append(f"entry {i}: hash mismatch (content altered?)")
        snap_path = os.path.join(SNAPSHOTS, e["snapshot_file"])
        if os.path.exists(snap_path):
            actual = hashlib.sha256(open(snap_path, "rb").read()).hexdigest()
            if actual != e["snapshot_sha256"]:
                problems.append(f"entry {i}: snapshot file hash mismatch")
        else:
            problems.append(f"entry {i}: snapshot file missing ({e['snapshot_file']})")
        prev = e["hash"]
    if os.path.exists(ANCHOR_F):
        anchor = json.load(open(ANCHOR_F))
        if entries and anchor.get("chain_head") != entries[-1]["hash"]:
            problems.append("anchor.json chain head != last journal entry")
    return (not problems), problems, len(entries)


# --------------------------------------------------------------------------
# One live cycle: fetch → snapshot → score → check → decide → journal
# --------------------------------------------------------------------------

def run_cycle():
    os.makedirs(SNAPSHOTS, exist_ok=True)
    os.makedirs(DATA, exist_ok=True)
    ts = utcnow()
    rows = fetch_universe()
    sol = next((r for r in rows if r["id"] == "solana"), None)
    if not sol:
        raise RuntimeError("SOL missing from universe response")
    stamp = ts.strftime("%Y%m%dT%H%M%SZ")
    snap = {"ts": iso(ts), "universe": rows}
    snap_file = f"{stamp}.json"
    snap_path = os.path.join(SNAPSHOTS, snap_file)
    with open(snap_path, "w") as f:
        json.dump(snap, f)
    snap_hash = hashlib.sha256(open(snap_path, "rb").read()).hexdigest()

    # history must be read BEFORE counting this snapshot for acceleration;
    # past_volumes reads all snapshot files, so exclude the one just written
    # by temporarily computing from files != snap_file
    universe = [r for r in rows if passes_universe_filter(r)]
    scored = []
    for r in universe:
        vols = []
        for fn in sorted(os.listdir(SNAPSHOTS)):
            if fn == snap_file:
                continue
            try:
                s = json.load(open(os.path.join(SNAPSHOTS, fn)))
                for x in s["universe"]:
                    if x["id"] == r["id"] and x.get("total_volume"):
                        vols.append(float(x["total_volume"]))
            except Exception:
                pass
        sc = score_token(r, vols[-12:])
        if sc:
            scored.append(sc)
    scored.sort(key=lambda s: s["score"], reverse=True)

    checked = []
    for sc in scored[:CANDIDATE_CHECKS]:
        checked.append(check_candidate(sc))
        time.sleep(0.4)
    picks = [c for c in checked if not c["rejected"]][:TOP_N]
    rejected = [c for c in checked if c["rejected"]]

    pf = load_portfolio()
    first = pf is None
    if first:
        pf = {"inception": iso(ts), "start_capital": START_CAPITAL,
              "cash": START_CAPITAL, "positions": {},
              "sol_start_price": sol["current_price"], "closed_picks": []}
    price = {r["id"]: (r.get("current_price") or 0.0) for r in rows}

    # close out positions that are being rotated away from; grade them vs SOL
    new_ids = {p["id"] for p in picks}
    for pid in list(pf["positions"].keys()):
        pos = pf["positions"][pid]
        exit_price = price.get(pid, pos["entry_price"])
        ret = (exit_price / pos["entry_price"] - 1.0) if pos["entry_price"] else 0.0
        sol_ret = (sol["current_price"] / pos["sol_entry_price"] - 1.0) \
            if pos.get("sol_entry_price") else 0.0
        if pid not in new_ids:
            pf["closed_picks"].append({
                "id": pid, "symbol": pos["symbol"], "entry_ts": pos["entry_ts"],
                "exit_ts": iso(ts), "return": ret, "sol_return": sol_ret,
                "beat_sol": ret > sol_ret})
            pf["cash"] += pos["units"] * exit_price
            del pf["positions"][pid]

    # portfolio value before rebalance (cash + holdings at current prices)
    value_before = pf["cash"] + sum(p["units"] * price.get(pid, p["entry_price"])
                                     for pid, p in pf["positions"].items())

    # rebalance: equal weight across picks. Continuing positions keep their
    # ORIGINAL entry (price/time/SOL reference) so outcomes grade honestly
    # over the whole holding period, not just the last cycle.
    actions = []
    if picks:
        target_each = value_before / len(picks)
        old_positions = dict(pf["positions"])
        for pid in list(pf["positions"].keys()):
            pos = pf["positions"][pid]
            pf["cash"] += pos["units"] * price.get(pid, pos["entry_price"])
            del pf["positions"][pid]
        for p in picks:
            units = target_each / p["price"]
            pf["cash"] -= units * p["price"]
            prev = old_positions.get(p["id"])
            pf["positions"][p["id"]] = {
                "symbol": p["symbol"], "units": units,
                "entry_price": prev["entry_price"] if prev else p["price"],
                "entry_ts": prev["entry_ts"] if prev else iso(ts),
                "sol_entry_price": prev["sol_entry_price"] if prev
                else sol["current_price"]}
            actions.append({"action": "HOLD" if prev else "BUY",
                            "id": p["id"], "symbol": p["symbol"],
                            "usd": round(target_each, 2), "price": p["price"]})
    pf_value = pf["cash"] + sum(p["units"] * price.get(pid, p["entry_price"])
                                for pid, p in pf["positions"].items())
    sol_units = START_CAPITAL / pf["sol_start_price"]
    bench_value = sol_units * sol["current_price"]
    save_portfolio(pf)

    pick_cards = []
    for rank, p in enumerate(picks, 1):
        pick_cards.append({
            "rank": rank, "id": p["id"], "symbol": p["symbol"], "name": p["name"],
            "price": p["price"], "score": round(p["score"], 3),
            "m1": p["m1"], "m24": p["m24"], "m7": p["m7"],
            "vol_accel": round(p["vol_accel"], 2), "turnover": round(p["turnover"], 4),
            "pool_reserve": p.get("pool_reserve"), "flags": p.get("flags", []),
            "reason": reason_for(p)})
    closed = pf["closed_picks"]
    hits = sum(1 for c in closed if c["beat_sol"])
    body = {
        "cycle": len(journal_entries()) + 1, "ts": iso(ts), "method": "v2",
        "snapshot_file": snap_file, "universe_size": len(universe),
        "sol_price": sol["current_price"],
        "picks": pick_cards,
        "rejected": [{"id": r["id"], "symbol": r["symbol"], "why": r["rejected"]}
                     for r in rejected],
        "actions": actions,
        "portfolio_value": round(pf_value, 2),
        "benchmark_value": round(bench_value, 2),
        "portfolio_return": round(pf_value / START_CAPITAL - 1.0, 4),
        "benchmark_return": round(bench_value / START_CAPITAL - 1.0, 4),
        "closed_picks": len(closed), "hits": hits,
        "first_cycle": first,
    }
    entry = append_journal(body, snap_hash)
    render_dashboard()
    return entry


# --------------------------------------------------------------------------
# Dashboard — one self-contained HTML file, regenerated every cycle
# --------------------------------------------------------------------------

CSS = """
:root{--bg:#0b0f14;--card:#131a22;--line:#233041;--txt:#e8eef4;--dim:#8fa3b8;
--up:#3fb97f;--down:#e05d5d;--accent:#7c6cff;--gold:#e8b64c}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:15px/1.55 -apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1060px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:30px;margin:0 0 2px}h2{font-size:19px;margin:28px 0 10px;color:var(--txt)}
.sub{color:var(--dim);margin:0 0 18px}
.ledger{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.stat .k{color:var(--dim);font-size:12px;text-transform:uppercase;letter-spacing:.06em}
.stat .v{font-size:24px;font-weight:700;margin-top:2px}
.up{color:var(--up)}.down{color:var(--down)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:16px 18px;margin:0 0 12px}
.card h3{margin:0 0 4px;font-size:17px}
.meta{color:var(--dim);font-size:13px}
.score{float:right;background:var(--accent);color:#fff;border-radius:8px;
padding:2px 10px;font-weight:700}
.flag{display:inline-block;background:#3a2b12;color:var(--gold);border:1px solid #6b5316;
border-radius:20px;padding:0 9px;font-size:12px;margin:2px 4px 2px 0}
table{width:100%;border-collapse:collapse;font-size:13.5px}
td,th{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--dim);font-weight:600}
.verify{background:#0e2418;border:1px solid #1f5138;border-radius:12px;padding:14px 18px}
code{background:#0a0e13;border:1px solid var(--line);border-radius:6px;padding:1px 6px}
footer{color:var(--dim);font-size:13px;margin-top:34px;border-top:1px solid var(--line);padding-top:14px}
.jentry{border-left:3px solid var(--accent);padding:2px 0 2px 14px;margin:0 0 16px}
"""


def _fmt_usd(x):
    return "—" if x is None else f"${x:,.0f}"


def _fmt_pct(x):
    if x is None:
        return "—"
    cls = "up" if x >= 0 else "down"
    return f'<span class="{cls}">{x * 100:+.2f}%</span>'


def render_dashboard():
    os.makedirs(os.path.dirname(DASHBOARD), exist_ok=True)
    entries = journal_entries()
    pf = load_portfolio() or {}
    ok, problems, n = verify_chain()
    if not entries:
        body = "<p>No cycles yet. Run <code>python3 agent.py</code>.</p>"
        doc = f"<!doctype html><meta charset=utf-8><title>Tailwind</title><style>{CSS}</style><div class=wrap>{body}</div>"
        open(DASHBOARD, "w").write(doc)
        return
    last = entries[-1]
    pret, bret = last["portfolio_return"], last["benchmark_return"]
    closed = last.get("closed_picks", 0)
    hits = last.get("hits", 0)
    hit_rate = f"{hits}/{closed} ({hits / closed:.0%})" if closed else "no closed picks yet"
    chain_stat = (f'<span class="up">chain verified · {n} entries</span>' if ok
                  else f'<span class="down">CHAIN PROBLEM: {html.escape("; ".join(problems))}</span>')
    stats = f"""
    <div class="ledger">
      <div class="stat"><div class="k">Paper portfolio</div>
        <div class="v">{_fmt_usd(last['portfolio_value'])}</div>
        <div>{_fmt_pct(pret)} since inception</div></div>
      <div class="stat"><div class="k">Just holding SOL</div>
        <div class="v">{_fmt_usd(last['benchmark_value'])}</div>
        <div>{_fmt_pct(bret)} same window</div></div>
      <div class="stat"><div class="k">Agent vs SOL</div>
        <div class="v">{_fmt_pct(pret - bret)}</div>
        <div>{'the agent is ahead — so far' if pret >= bret else 'the agent is BEHIND buy-and-hold — it says so itself'}</div></div>
      <div class="stat"><div class="k">Pick hit-rate vs SOL</div>
        <div class="v">{hit_rate}</div>
        <div>closed picks only</div></div>
      <div class="stat"><div class="k">Record</div>
        <div class="v">{n} cycles</div>
        <div>since {html.escape(pf.get('inception', '—'))}</div></div>
    </div>
    <div class="verify" style="margin-top:12px"><b>Tamper-evident record:</b> {chain_stat}.
    Every decision above was hash-chained to the CoinGecko snapshot that caused it
    <i>before</i> its outcome was known. Check it yourself:
    <code>python3 agent.py --verify</code></div>"""

    picks_html = ""
    for p in last["picks"]:
        flags = "".join(f'<span class="flag">{html.escape(f)}</span>' for f in p["flags"])
        picks_html += f"""
    <div class="card"><span class="score">score {p['score']}</span>
      <h3>#{p['rank']} {html.escape(p['symbol'])} · {html.escape(p['name'])}</h3>
      <div class="meta">${p['price']:,.6g} · 1h {p['m1']:+.1f}% · 24h {p['m24']:+.1f}% ·
      7d {p['m7']:+.1f}% · volume accel ×{p['vol_accel']} · turnover {p['turnover']:.1%} ·
      pool reserves {_fmt_usd(p['pool_reserve'])}</div>
      <p>{html.escape(p['reason'])}</p>{flags}</div>"""
    if last.get("rejected"):
        rej = "".join(f"<tr><td>{html.escape(r['symbol'])}</td><td>{html.escape(r['why'])}</td></tr>"
                      for r in last["rejected"])
        picks_html += (f"<div class='card'><h3>Rejected by the gates this cycle</h3>"
                       f"<table>{rej}</table></div>")

    journal_html = ""
    for e in reversed(entries[-12:]):
        acts = ", ".join(f"{a['action']} {a['symbol']}" for a in e["actions"]) or "no trades"
        journal_html += f"""
    <div class="jentry"><b>Cycle {e['cycle']}</b> · {html.escape(e['ts'])} ·
    universe {e['universe_size']} · SOL ${e['sol_price']:,.2f}<br>
    {html.escape(acts)}<br>
    <span class="meta">Portfolio {_fmt_usd(e['portfolio_value'])} ({_fmt_pct(e['portfolio_return'])})
    vs SOL {_fmt_usd(e['benchmark_value'])} ({_fmt_pct(e['benchmark_return'])}) ·
    entry hash <code>{e['hash'][:16]}…</code></span></div>"""

    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>Tailwind — the self-accountable Solana momentum agent</title>
<style>{CSS}</style></head>
<body><div class="wrap">
<h1>🌬️ Tailwind</h1>
<p class="sub">An autonomous agent that ranks Solana's long tail by <b>momentum</b>
(rate of change, never level), commits its picks to a paper portfolio, and
<b>grades itself against just holding SOL</b> — in public, win or lose.
Last cycle: {html.escape(last['ts'])}. Data by Coingecko API.</p>
{stats}
<h2>Current picks</h2>
{picks_html or '<p class="meta">No picks passed the gates this cycle. The agent would rather hold nothing than chase dust.</p>'}
<h2>Decision journal</h2>
{journal_html}
<footer>
<b>How it decides:</b> deterministic scoring over CoinGecko market data —
multi-window momentum (1h/24h/7d, saturating-transformed so one parabolic print
cannot dominate), adjusted for volatility, volume acceleration
measured against the agent's own snapshot history, and turnover. No LLM touches
a decision. Candidates must pass a liquidity gate (real pool reserves via
CoinGecko's onchain data) and read-only Solana checks (mint/freeze authorities,
total supply vs CoinGecko's) before they can be picked. Paper portfolio only:
no wallet, no transactions, no real money — the agent's actions are its
published, pre-committed decisions. Past paper performance is not a promise of
anything; that is rather the point of publishing it.<br><br>
Data by Coingecko API · On-chain data via public Solana RPC (read-only) ·
Built for the Superteam × CoinGecko Long Tail Hackathon, AI Agents track.
</footer>
</div></body></html>"""
    with open(DASHBOARD, "w") as f:
        f.write(doc)


# --------------------------------------------------------------------------
# REPLAY — a historical BACKTEST. Not the live record. Read the caveats.
# --------------------------------------------------------------------------

def fetch_replay_history(days=60, top_n=25):
    """Reconstruct daily series for today's top tokens from CoinGecko history.

    CAVEAT (survivorship): the universe is TODAY's — tokens that died before
    today are absent, which flatters any backtest. Approximations: historical
    market cap = price × today's circulating supply; 1h momentum and pool
    liquidity do not exist historically and are not simulated.
    """
    os.makedirs(HISTORY, exist_ok=True)
    rows = fetch_universe()
    keep = [r for r in rows if r["id"] not in EXCLUDE_IDS
            and (r.get("market_cap") or 0) >= MIN_MARKET_CAP][:top_n]
    keep_ids = [r["id"] for r in keep] + ["solana"]
    supply = {r["id"]: (r.get("circulating_supply") or 0) for r in rows}
    meta = {r["id"]: {"symbol": (r.get("symbol") or "?").upper(),
                      "name": r.get("name") or r["id"]} for r in rows}
    series = {}
    hdr = {"x-cg-pro-api-key": CG_KEY} if CG_KEY else None
    for cid in keep_ids:
        d = http_json(f"{CG_BASE}/coins/{cid}/market_chart?vs_currency=usd"
                      f"&days={days}&interval=daily", ttl=0, headers=hdr, quiet=True)
        if not d or not d.get("prices"):
            print(f"  ! no history for {cid}")
            continue
        series[cid] = {"prices": d["prices"], "volumes": d.get("total_volumes", []),
                       "supply_now": supply.get(cid, 0), **meta.get(cid, {})}
        print(f"  history {cid}: {len(d['prices'])} daily points")
        time.sleep(2.0)
    with open(os.path.join(HISTORY, "series.json"), "w") as f:
        json.dump(series, f)
    return series


def run_replay():
    path = os.path.join(HISTORY, "series.json")
    if not os.path.exists(path):
        print("No history/series.json — run --fetch-history first.")
        return None
    series = json.load(open(path))
    sol = series.get("solana")
    if not sol:
        print("SOL series missing; cannot benchmark.")
        return None
    # align on SOL's day grid (YYYY-MM-DD)
    def by_day(pts):
        return {datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d"): v
                for ts, v in pts}
    sol_p = by_day(sol["prices"])
    days = sorted(sol_p.keys())
    data = {}
    for cid, s in series.items():
        p, v = by_day(s["prices"]), by_day(s.get("volumes", []))
        data[cid] = (p, v, s)
    cash, positions = START_CAPITAL, {}
    sol_start = sol_p[days[7]]
    values = []
    closed = []
    for di in range(7, len(days)):
        day = days[di]
        rows = []
        for cid, (p, v, s) in data.items():
            if cid == "solana" or cid in EXCLUDE_IDS or day not in p:
                continue
            hist_days = days[max(0, di - 7):di + 1]
            if any(d not in p for d in hist_days):
                continue
            price = p[day]
            m24 = (price / p[days[di - 1]] - 1) * 100
            m7 = (price / p[days[di - 7]] - 1) * 100
            rows.append({"id": cid, "symbol": s.get("symbol", "?"),
                         "name": s.get("name", cid), "current_price": price,
                         "market_cap": price * (s.get("supply_now") or 0),
                         "total_volume": v.get(day, 0),
                         "price_change_percentage_1h_in_currency": 0.0,
                         "price_change_percentage_24h_in_currency": m24,
                         "price_change_percentage_7d_in_currency": m7,
                         "high_24h": price, "low_24h": price * (1 - abs(m24) / 100),
                         "total_supply": s.get("supply_now")})
        scored = []
        for r in rows:
            hv = [data[r["id"]][1].get(d, 0) for d in days[max(0, di - 12):di]]
            sc = score_token(r, [x for x in hv if x])
            if sc:
                scored.append(sc)
        scored.sort(key=lambda s: s["score"], reverse=True)
        picks = scored[:TOP_N]
        price_now = {r["id"]: r["current_price"] for r in rows}
        price_now["solana"] = sol_p[day]
        new_ids = {p["id"] for p in picks}
        for pid in list(positions.keys()):
            if pid not in new_ids:
                pos = positions.pop(pid)
                ret = price_now.get(pid, pos["entry"]) / pos["entry"] - 1
                sret = sol_p[day] / pos["sol_entry"] - 1
                closed.append({"id": pid, "return": ret, "sol_return": sret,
                                "beat_sol": ret > sret})
                cash += pos["units"] * price_now.get(pid, pos["entry"])
        value = cash + sum(p["units"] * price_now.get(pid, p["entry"])
                           for pid, p in positions.items())
        if picks:
            each = value / len(picks)
            old = dict(positions)
            for pid in list(positions.keys()):
                cash += positions[pid]["units"] * price_now.get(pid, positions[pid]["entry"])
                del positions[pid]
            for p in picks:
                units = each / p["price"]
                cash -= units * p["price"]
                prev = old.get(p["id"])
                positions[p["id"]] = {"units": units,
                                      "entry": prev["entry"] if prev else p["price"],
                                      "sol_entry": prev["sol_entry"] if prev else sol_p[day]}
        value = cash + sum(p["units"] * price_now.get(pid, p["entry"])
                           for pid, p in positions.items())
        values.append({"day": day, "value": round(value, 2),
                       "sol_value": round(START_CAPITAL / sol_start * sol_p[day], 2)})
    final = values[-1] if values else {"value": START_CAPITAL, "sol_value": START_CAPITAL}
    peak, maxdd = -1.0, 0.0
    for v in values:
        peak = max(peak, v["value"])
        if peak > 0:
            maxdd = min(maxdd, v["value"] / peak - 1)
    hits = sum(1 for c in closed if c["beat_sol"])
    report = {"label": "BACKTEST — reconstructed history, NOT the live record",
              "caveats": ["Universe is today's top tokens (survivorship bias).",
                          "Historical market cap approximated as price × today's supply.",
                          "No 1h momentum, no liquidity/on-chain gates historically.",
                          "The live, hash-chained journal is the real track record."],
              "days": len(values), "agent_return": round(final["value"] / START_CAPITAL - 1, 4),
              "sol_return": round(final["sol_value"] / START_CAPITAL - 1, 4),
              "max_drawdown": round(maxdd, 4),
              "closed_picks": len(closed), "hits": hits, "series": values}
    with open(os.path.join(HISTORY, "backtest-report.json"), "w") as f:
        json.dump(report, f, indent=1)
    md = [f"# BACKTEST — reconstructed history (not the live record)\n",
          f"Window: {values[0]['day']} → {values[-1]['day']} ({len(values)} daily cycles)\n",
          f"- Agent: {report['agent_return']:+.2%} · SOL buy-and-hold: {report['sol_return']:+.2%}",
          f"- Max drawdown: {report['max_drawdown']:.2%}",
          f"- Closed picks beating SOL: {hits}/{len(closed)}\n",
          "## Caveats (read before quoting any number)"]
    md += [f"- {c}" for c in report["caveats"]]
    with open(os.path.join(HISTORY, "BACKTEST.md"), "w") as f:
        f.write("\n".join(md) + "\n")
    return report


# --------------------------------------------------------------------------
# Self-test (offline fixtures)
# --------------------------------------------------------------------------

def selftest():
    global JOURNAL, ANCHOR_F, SNAPSHOTS
    import tempfile
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name)
        ok = ok and cond

    base = {"id": "x", "symbol": "x", "name": "X", "current_price": 10.0,
            "market_cap": 50_000_000, "total_volume": 5_000_000,
            "price_change_percentage_1h_in_currency": 1.0,
            "price_change_percentage_24h_in_currency": 5.0,
            "price_change_percentage_7d_in_currency": 12.0,
            "high_24h": 10.4, "low_24h": 9.6, "total_supply": 1_000_000}
    hot = score_token(base, [2_000_000, 2_100_000, 2_050_000])
    flat = score_token({**base, "id": "y",
                        "price_change_percentage_24h_in_currency": 0.1,
                        "price_change_percentage_7d_in_currency": -0.2}, [])
    check("scoring ranks momentum above flat", hot and flat and hot["score"] > flat["score"])
    check("missing data returns None", score_token({**base, "current_price": 0}, []) is None)
    r = reason_for({**hot, "pool_reserve": 250_000, "mint_info": None})
    check("reason cites real numbers", ("+5.0%" in r) and ("×" in r) and ("median" in r))

    tmp = tempfile.mkdtemp()
    JOURNAL, ANCHOR_F, SNAPSHOTS = (os.path.join(tmp, "j.jsonl"),
                                    os.path.join(tmp, "a.json"),
                                    os.path.join(tmp, "snaps"))
    os.makedirs(SNAPSHOTS)
    for i in (1, 2):
        fn = f"s{i}.json"
        open(os.path.join(SNAPSHOTS, fn), "w").write(json.dumps({"i": i}))
        h = hashlib.sha256(open(os.path.join(SNAPSHOTS, fn), "rb").read()).hexdigest()
        append_journal({"cycle": i, "ts": iso(), "snapshot_file": fn,
                        "universe_size": 1, "sol_price": 100.0, "picks": [],
                        "rejected": [], "actions": [], "portfolio_value": 10000.0,
                        "benchmark_value": 10000.0, "portfolio_return": 0.0,
                        "benchmark_return": 0.0, "closed_picks": 0, "hits": 0,
                        "first_cycle": i == 1}, h)
    good, problems, n = verify_chain()
    check("hash chain verifies", good and n == 2)
    lines = open(JOURNAL).read().splitlines()
    tampered = json.loads(lines[0])
    tampered["portfolio_value"] = 99999.0
    open(JOURNAL, "w").write(json.dumps(tampered) + "\n" + lines[1] + "\n")
    bad, problems, _ = verify_chain()
    check("tampering is detected", not bad and len(problems) >= 1)
    print("SELFTEST " + ("PASS" if ok else "FAIL"))
    return ok


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Tailwind — self-accountable Solana momentum agent")
    ap.add_argument("--loop", action="store_true", help="keep cycling")
    ap.add_argument("--interval", type=int, default=900, help="seconds between cycles")
    ap.add_argument("--verify", action="store_true", help="verify the journal hash chain")
    ap.add_argument("--replay", action="store_true", help="run the labelled historical BACKTEST")
    ap.add_argument("--fetch-history", action="store_true",
                    help="fetch/rebuild the backtest history series from CoinGecko")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dashboard", action="store_true", help="re-render dashboard only")
    args = ap.parse_args()

    if args.selftest:
        return 0 if selftest() else 1
    if args.verify:
        ok, problems, n = verify_chain()
        print(f"journal entries: {n}")
        if ok:
            print("CHAIN VERIFIED — every entry, hash link and snapshot checks out.")
            return 0
        print("CHAIN PROBLEMS:")
        for p in problems:
            print(" -", p)
        return 1
    if args.fetch_history:
        fetch_replay_history()
        return 0
    if args.replay:
        rep = run_replay()
        if rep:
            print(f"BACKTEST ({rep['days']} days): agent {rep['agent_return']:+.2%} "
                  f"vs SOL {rep['sol_return']:+.2%}, max DD {rep['max_drawdown']:.2%}, "
                  f"picks beat SOL {rep['hits']}/{rep['closed_picks']}")
            print("Caveats: " + " ".join(rep["caveats"]))
        return 0
    if args.dashboard:
        render_dashboard()
        print("dashboard re-rendered")
        return 0

    while True:
        e = run_cycle()
        print(f"cycle {e['cycle']} @ {e['ts']}: universe {e['universe_size']}, "
              f"picks {[p['symbol'] for p in e['picks']] or 'none'}, "
              f"portfolio ${e['portfolio_value']:,.2f} ({e['portfolio_return']:+.2%}) "
              f"vs SOL ${e['benchmark_value']:,.2f} ({e['benchmark_return']:+.2%}), "
              f"hash {e['hash'][:16]}…")
        if not args.loop:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
