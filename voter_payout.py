#!/usr/bin/env python3
"""voter_payout.py - plan an IceRoot validator's reward-sharing payout to its voters.

Read-only. It never signs or sends a transaction and never asks for a key.

For one sharing interval it:
  1. reads the validator's terms (payout address, share, interval) from the indexer,
  2. finds every account that could have carried vote weight in that interval
     (current voters from the relay, past voters from the indexer's vote history),
  3. asks the indexer's /validator/sharing what each of them is owed (expected)
     and has already received (credited), one heavy read at a time, with a resumable cache,
  4. splits what is still owed into transfers of at most 256 recipients whose balance rows
     (with the payer's own) stay under the relay's limit of 4,096, and leaves out, with a
     note, a voter who holds too many assets to be paid by any transfer,
     prices each one with the relay's live fee schedule, and flags payouts smaller
     than the fee they add,
  5. writes CSV files you can check and pay from, and a summary.

The amounts come from the indexer's own measurement (docs/spec/indexer.md section 6),
so a payout made from this plan is what the explorer counts as received.
Standard library only.  Python 3.9+.
"""
import argparse, csv, json, math, os, sys, time, urllib.error, urllib.request
from decimal import Decimal, getcontext

getcontext().prec = 60
BASE = 10**18                     # base units per ROOT
NET = {"blockchain": "iceroot", "network": "testnet"}
DEFAULT_INDEXER = "https://api-testnet.iceroot.com/indexer/api"
DEFAULT_RELAY = "http://127.0.0.1:17669/api"
MAX_OUTPUTS = 256                 # TRANSFER output limit (wallets_send-receive.md)
# A relay refuses a transfer (too_many_balance_rows) when the balances its recipients hold, once per
# credit, plus the payer's own (counted for at most half of the limit) pass 4,096 (assets.md section 13,
# indexer.md section 6.8). Anyone can send a voter assets, so this is read again before every payout.
ROW_LIMIT = 4096
DEFAULT_ROW_BUDGET = 3584         # leave room below the limit: balances can grow before the block
# Size of a ROOT TRANSFER from an account that has already sent before, measured from
# chain transactions: 3,414 bytes plus 48 bytes per output (empty memo).
TX_BASE_BYTES, TX_OUTPUT_BYTES, FIRST_TX_KEY_BYTES = 3414, 48, 1952


def roots(units):
    """Base units -> exact decimal ROOT string, without trailing zeros."""
    s = format(Decimal(int(units)) / BASE, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


class Api:
    def __init__(self, url, name, delay, verbose):
        self.url, self.name, self.delay, self.verbose = url.rstrip("/"), name, delay, verbose
        self.last = 0.0

    def post(self, route, body, heavy=False, tries=8):
        body = dict(body, network_identifier=NET)
        data = json.dumps(body).encode()
        wait = 2.0
        for attempt in range(tries):
            gap = self.delay * (2 if heavy else 1) - (time.monotonic() - self.last)
            if gap > 0:
                time.sleep(gap)
            self.last = time.monotonic()
            req = urllib.request.Request(self.url + route, data, {"content-type": "application/json",
                                                                  "user-agent": "voter-payout/0.1"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                raw = e.read() or b"{}"
                try:
                    err = json.loads(raw)
                except ValueError:
                    err = {"message": raw[:200].decode("utf-8", "replace")}
                if e.code in (429, 503) and attempt < tries - 1:
                    retry = float(e.headers.get("retry-after") or 0) or wait
                    if self.verbose:
                        print(f"  {self.name} {route}: HTTP {e.code}, waiting {retry:.0f}s", file=sys.stderr)
                    time.sleep(retry)
                    wait = min(wait * 2, 60)
                    continue
                raise SystemExit(f"{self.name} {route}: HTTP {e.code} {err}")
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt < tries - 1:
                    time.sleep(wait)
                    wait = min(wait * 2, 60)
                    continue
                raise SystemExit(f"{self.name} {route}: {e}")

    def pages(self, route, body, key, limit=100, heavy=False):
        offset = 0
        while True:
            page = self.post(route, dict(body, offset=offset, limit=limit), heavy=heavy)
            rows = page.get(key) or []
            yield from rows
            nxt = page.get("next_offset")
            if nxt is None or not rows:
                return
            offset = nxt


def find_interval(idx, vid, start):
    """The interval to pay: the given start, else the newest one still settling."""
    page = idx.post("/validator/sharing", {"validator_identifier": vid, "limit": 20}, heavy=True)
    ivs = page.get("intervals") or []
    if not ivs:
        raise SystemExit("No sharing interval has ended yet for this validator "
                         "(terms take effect at the first interval start 24 h after the declaration).")
    if start is not None:
        for iv in ivs:
            if iv["start_seconds"] == start:
                return iv, ivs
        raise SystemExit(f"No interval starts at {start}. Recent starts: {[i['start_seconds'] for i in ivs]}")
    for iv in ivs:                              # newest first
        if iv["state"] == "settling":
            return iv, ivs
    return ivs[0], ivs


def candidate_voters(idx, relay, vid, s, e, verbose):
    """Accounts that may have carried weight for the validator at a snapshot in [s, e).

    A voter whose vote did not name the validator at any time in the interval has no
    expected share, so we skip it without the heavy sharing read.  When unsure we keep it.
    Timestamps from the indexer are in ms, interval bounds in network seconds; we compare
    vote times with the interval's own start_ms / end_ms.
    """
    current = {v["address"] for v in relay.pages("/validator/voters", {"validator_identifier": vid}, "voters")}
    naming = {}                                 # voter -> [ms of votes that name the validator]
    for v in idx.pages("/search/votes", {"validator_identifier": vid}, "votes"):
        naming.setdefault(v["voter"], []).append(v["timestamp"])
    keep, reasons, need_history = [], {}, []
    for addr in sorted(set(naming) | current):
        ts = sorted(naming.get(addr, []))
        if any(s <= t < e for t in ts):
            keep.append(addr); reasons[addr] = "voted for it in the interval"
        elif not any(t < s for t in ts):
            if addr in current and not ts:
                keep.append(addr); reasons[addr] = "current voter (no history found)"
            else:
                reasons[addr] = "skip: first voted for it after the interval"
        elif addr in current and not any(t >= e for t in ts):
            keep.append(addr); reasons[addr] = "named it before the interval and still does"
        else:
            need_history.append(addr)
    for addr in need_history:                   # cheap key-field searches
        hist = sorted(idx.pages("/search/votes", {"voter": addr}, "votes"), key=lambda v: v["timestamp"])
        before = [v for v in hist if v["timestamp"] <= s]
        named_at_start = bool(before) and any(x["validator"] == vid["name"] for x in before[-1]["votes"])
        if named_at_start:
            keep.append(addr); reasons[addr] = "named it at the interval start"
        else:
            reasons[addr] = "skip: had moved its vote away before the interval"
    if verbose:
        print(f"  voters: {len(current)} current, {len(naming)} with history, "
              f"{len(need_history)} history checks, {len(keep)} to measure", file=sys.stderr)
    return keep, reasons


def voter_report(idx, voter, names, days):
    """What one voter was owed and received from each validator it votes for."""
    if not names:
        hist = sorted(idx.pages("/search/votes", {"voter": voter}, "votes"), key=lambda v: v["timestamp"])
        if not hist:
            raise SystemExit(f"{voter} has never voted.")
        names = [x["validator"] for x in hist[-1]["votes"]]
        print(f"{voter} votes for {len(names)} validators (its latest vote).")
    tot_e = tot_c = 0
    rows = []
    for name in names:
        terms = idx.post("/validator/terms", {"validator_identifier": {"name": name}})
        if not terms.get("terms"):
            rows.append((name, "no terms declared", "", "", "", ""))
            continue
        page = idx.post("/validator/sharing", {"validator_identifier": {"name": name}, "voter": voter,
                                               "window_days": days, "limit": 100}, heavy=True)
        f = terms.get("in_force") or terms["terms"][-1]
        summ = (page.get("summary") or {}).get("voter") or {"expected": "0", "credited": "0", "shortfall": "0"}
        settling = [i for i in page.get("intervals") or [] if i["state"] == "settling" and i.get("voter")]
        open_owed = sum(max(int(i["voter"]["expected"]) - int(i["voter"]["credited"]), 0) for i in settling)
        tot_e += int(summ["expected"]); tot_c += int(summ["credited"])
        rows.append((name, f"{f['share_basis_points']/100:g}%/{f['interval_days']}d",
                     roots(summ["expected"]), roots(summ["credited"]), roots(summ["shortfall"]), roots(open_owed)))
    w = max(len(r[0]) for r in rows)
    print(f"\nClosed intervals of the last {days} days, from the indexer's measurement:")
    print(f"{'validator':<{w}}  {'terms':<9} {'owed':>22} {'received':>22} {'shortfall':>22} {'still payable':>22}")
    for r in rows:
        print(f"{r[0]:<{w}}  {r[1]:<9} {r[2]:>22} {r[3]:>22} {r[4]:>22} {r[5]:>22}")
    print(f"{'total':<{w}}  {'':<9} {roots(tot_e):>22} {roots(tot_c):>22} {roots(tot_e - tot_c):>22}")
    print("'still payable' is owed for intervals whose receipt window is still open.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("validator", nargs="*", help="validator name, e.g. budfoxpro (with --voter: zero or more names)")
    ap.add_argument("--voter", help="voter mode: show what this address was owed and received (no validator needed)")
    ap.add_argument("--days", type=int, default=30, choices=(30, 90, 365), help="voter mode window (default 30)")
    ap.add_argument("--indexer", default=DEFAULT_INDEXER, help=f"indexer API (default {DEFAULT_INDEXER})")
    ap.add_argument("--relay", default=DEFAULT_RELAY, help=f"relay API (default {DEFAULT_RELAY})")
    ap.add_argument("--interval", type=int, help="start_seconds of the interval to pay (default: newest settling)")
    ap.add_argument("--min-payout", default="0", help="skip recipients owed less than this many ROOT (default 0: pay everyone)")
    ap.add_argument("--batch-size", type=int, default=MAX_OUTPUTS, help="recipients per transfer, at most 256")
    ap.add_argument("--row-budget", type=int, default=DEFAULT_ROW_BUDGET,
                    help=f"most balance rows per transfer, with the payer's own (limit {ROW_LIMIT}, default {DEFAULT_ROW_BUDGET})")
    ap.add_argument("--memo", default="", help="memo for the payout transfers (public, max 255 bytes)")
    ap.add_argument("--out", default=".", help="folder for the CSV files")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests; heavy reads wait twice this")
    ap.add_argument("--refresh", action="store_true", help="ignore the cache and re-read every voter (use after paying, to verify)")
    ap.add_argument("--max-voters", type=int, help="measure only the first N candidates (for a quick trial)")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args()
    verbose = not a.quiet
    if not 1 <= a.batch_size <= MAX_OUTPUTS:
        raise SystemExit("--batch-size must be 1..256")
    if not 1 <= a.row_budget <= ROW_LIMIT:
        raise SystemExit(f"--row-budget must be 1..{ROW_LIMIT}")
    memo_bytes = len(a.memo.strip().encode())
    if memo_bytes > 255:
        raise SystemExit("memo is longer than 255 bytes")
    min_payout = int(Decimal(a.min_payout) * BASE)

    idx = Api(a.indexer, "indexer", a.delay, verbose)
    if a.voter:
        return voter_report(idx, a.voter, a.validator, a.days)
    if len(a.validator) != 1:
        raise SystemExit("name exactly one validator (or use --voter <address>)")
    a.validator = a.validator[0]
    relay = Api(a.relay, "relay", min(a.delay, 0.4), verbose)
    vid = {"name": a.validator}

    # Both services must be on the same chain.
    st_i = idx.post("/indexer/status", {})
    st_r = relay.post("/network/status", {})
    g_r = st_r.get("genesis_block_identifier", {}).get("hash")
    if st_i.get("genesis_hash") and g_r and st_i["genesis_hash"] != g_r:
        raise SystemExit(f"indexer genesis {st_i['genesis_hash']} differs from relay genesis {g_r}")

    terms = idx.post("/validator/terms", {"validator_identifier": vid})
    if not terms.get("terms"):
        raise SystemExit(f"{a.validator} has declared no reward-sharing terms (SHARE_DECLARE).")
    iv, recent = find_interval(idx, vid, a.interval)
    t = iv["terms"]
    payout = t["payout_address"]
    s_ms, e_ms = iv["start_ms"], iv["end_ms"]
    state = iv["state"]
    when = lambda ms: time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms / 1000))
    print(f"Validator {a.validator}: {t['share_basis_points']/100:g}% every {t['interval_days']} day(s), payout address {payout}")
    print(f"Interval {iv['start_seconds']}: {when(s_ms)} -> {when(e_ms)}, state {state}")
    print(f"  pool {roots(iv['pool'])} ROOT, owed {roots(iv['owed'])}, expected {roots(iv['expected'])}, "
          f"already credited {roots(iv['credited'])}, shortfall {roots(iv['shortfall'])}")
    if state == "closed":
        print("  WARNING: this interval is closed. Its receipt window is over, so a payment now credits nothing to it.")
    else:
        d = iv["end_ms"] - iv["start_ms"]
        print(f"  Receipt window closes {when(e_ms + d)}: payments must be in a block before then.")
    if int(iv["expected"]) == 0:
        print("Nothing is expected for this interval (no blocks produced, or no voters). Nothing to pay.")
        return

    # Measure each voter, resumable.
    cache_dir = os.path.join(os.path.expanduser("~/.cache/voter-payout"), a.validator)
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f"{iv['start_seconds']}.json")
    cache = {}
    if os.path.exists(cache_file) and not a.refresh:
        with open(cache_file) as f:
            cache = json.load(f)
    voters, reasons = candidate_voters(idx, relay, vid, s_ms, e_ms, verbose)
    if a.max_voters:
        voters = voters[:a.max_voters]
    todo = [v for v in voters if v not in cache]
    if verbose and todo:
        eta = len(todo) * a.delay * 2
        print(f"  measuring {len(todo)} voters ({len(voters)-len(todo)} cached), about {eta/60:.0f} min", file=sys.stderr)
    for n, addr in enumerate(todo, 1):
        page = idx.post("/validator/sharing", {"validator_identifier": vid, "voter": addr, "window_days": 30, "limit": 50}, heavy=True)
        line = next((x.get("voter") for x in page.get("intervals") or [] if x["start_seconds"] == iv["start_seconds"]), None)
        cache[addr] = line or {"expected": "0", "credited": "0", "shortfall": "0"}
        if n % 20 == 0 or n == len(todo):
            with open(cache_file + ".tmp", "w") as f:
                json.dump(cache, f)
            os.replace(cache_file + ".tmp", cache_file)
            if verbose:
                print(f"  {n}/{len(todo)}", file=sys.stderr)

    # Plan.
    fees = relay.post("/network/fees", {"estimates": []})["fees"]
    min_fee = int(fees["min_fee"]); allowance = int(fees["witness_allowance"]["ml-dsa-65"])
    addon = int(fees["add_on_bytes"]["TRANSFER"])
    per_output_fee = TX_OUTPUT_BYTES // 2 * min_fee
    rows, pay = [], []
    for addr in voters:
        v = cache[addr]
        exp, cred = int(v["expected"]), int(v["credited"])
        rem = max(exp - cred, 0)
        if rem == 0:
            why = "nothing owed" if exp == 0 else "already paid"
        elif rem < min_payout:
            why = "below --min-payout"
        else:
            why = "pay"
            pay.append((addr, rem))
        dust = 0 < rem < per_output_fee
        rows.append([addr, roots(exp), roots(cred), roots(rem), why, "yes" if dust else "", reasons.get(addr, "")])
    pay.sort(key=lambda x: (-x[1], x[0]))

    os.makedirs(a.out, exist_ok=True)
    tag = f"{a.validator}-{iv['start_seconds']}"
    balance = None
    bal = relay.post("/account/balance", {"account_identifier": {"address": payout}})
    balance = sum(int(b["value"]) for b in bal.get("balances", []) if b.get("currency", {}).get("symbol") in ("tROOT", "ROOT"))
    own = min(len(bal.get("balances") or []), ROW_LIMIT // 2)   # the payer's rows count for at most half

    # Balance rows of every recipient, read now from the relay (indexer.md section 6.8).
    if verbose and pay:
        print(f"  reading the balances of {len(pay)} recipients from the relay, about {len(pay) * relay.delay / 60:.0f} min", file=sys.stderr)
    held = {}
    for addr, _ in pay:
        r = relay.post("/account/balance", {"account_identifier": {"address": addr}})
        held[addr] = len(r.get("balances") or [])
    blocked = [(addr, rem) for addr, rem in pay if own + held[addr] > ROW_LIMIT]
    pay = [(addr, rem) for addr, rem in pay if own + held[addr] <= ROW_LIMIT]
    for row in rows:
        if any(row[0] == b for b, _ in blocked):
            row[4] = "too many assets to be paid by a transfer"
    with open(os.path.join(a.out, f"payout-{tag}-voters.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["address", "expected_root", "credited_root", "remaining_root", "action", "smaller_than_its_fee", "why_measured", "balance_rows"])
        w.writerows([r + [held.get(r[0], "")] for r in rows])

    # Pack: at most --batch-size recipients, and own + their rows within --row-budget. A voter whose
    # rows alone pass the budget (but not the limit) gets a transfer of its own.
    batches, cur, cur_rows = [], [], own
    for addr, rem in pay:
        r = held[addr]
        if cur and (len(cur) >= a.batch_size or cur_rows + r > a.row_budget):
            batches.append(cur); cur, cur_rows = [], own
        cur.append((addr, rem)); cur_rows += r
    if cur:
        batches.append(cur)

    # New batch files never reuse the name of a batch that pay.mjs has signed (it keeps a journal,
    # <batch>.sent.json, and would skip a confirmed one). Unsigned files of an earlier plan are replaced.
    names = lambda: os.listdir(a.out)
    pfx = lambda run: f"payout-{tag}-r{run}-" if run > 1 else f"payout-{tag}-"
    run = 1
    while any(n.startswith(pfx(run) + "batch") and n.endswith(".sent.json") for n in names()):
        run += 1
    prefix = pfx(run)
    for n in names():
        if n.startswith(prefix + "batch") and n.endswith(".csv"):
            os.remove(os.path.join(a.out, n))
    total_pay = total_fee = 0
    for b, chunk in enumerate(batches, 1):
        size = TX_BASE_BYTES + TX_OUTPUT_BYTES * len(chunk) + memo_bytes
        fee = (addon + math.ceil(max(size - allowance, 0) / 2)) * min_fee
        amount = sum(x[1] for x in chunk)
        total_pay += amount; total_fee += fee
        with open(os.path.join(a.out, f"{prefix}batch{b:02d}.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["recipient", "amount_root"])
            w.writerows([[addr, roots(units)] for addr, units in chunk])
        rows_n = own + sum(held[x[0]] for x in chunk)
        print(f"  batch {b:02d}: {len(chunk)} recipients, {roots(amount)} ROOT, fee about {roots(fee)} ROOT, {rows_n} balance rows")

    # Completeness: the voters' expected shares must add up to the interval's expected total.
    measured = sum(int(cache[v]["expected"]) for v in voters)
    if a.max_voters:
        print(f"  (trial: {len(voters)} voters measured, so the total check is skipped)")
    elif measured == int(iv["expected"]):
        print(f"  check: the {len(voters)} voters' expected shares add up exactly to the interval's {roots(iv['expected'])} ROOT")
    else:
        print(f"  WARNING: the voters' expected shares add up to {roots(measured)} ROOT, not the interval's "
              f"{roots(iv['expected'])}. A voter may be missing; run again with --refresh.")
    dust_n = sum(1 for _, r in pay if r < per_output_fee)
    dust_amt = sum(r for _, r in pay if r < per_output_fee)
    print(f"\nTo pay: {len(pay)} voters, {roots(total_pay)} ROOT in {len(batches)} transfer(s), fees about {roots(total_fee)} ROOT")
    print(f"  measured {len(voters)} voters; already paid or owed nothing: {sum(1 for r in rows if r[4] in ('already paid','nothing owed'))}")
    if dust_n:
        print(f"  {dust_n} payouts ({roots(dust_amt)} ROOT in all) are smaller than the {roots(per_output_fee)} ROOT fee each adds."
              f" Skipping them with --min-payout leaves them as a public shortfall.")
    if blocked:
        print(f"  LEFT OUT: {len(blocked)} voter(s) hold too many assets to be paid by any transfer now"
              f" ({roots(sum(r for _, r in blocked))} ROOT). Tell them that burning or sending away some assets"
              f" makes the account payable; they stay a public shortfall until then:")
        for addr, rem in blocked:
            print(f"    {addr}: {held[addr]} balance rows, owed {roots(rem)} ROOT")
    if balance is not None:
        need = total_pay + total_fee
        ok = "enough" if balance >= need else "NOT ENOUGH"
        print(f"  payout address balance {roots(balance)} ROOT, needs {roots(need)}: {ok}")
    print(f"  files: {os.path.abspath(a.out)}/{prefix}batch*.csv")
    print("  Fees are an estimate from measured transfer sizes; the wallet's review shows the exact fee."
          " An account's first transfer is larger because it carries its public key.")
    print("After paying, run again with --refresh to confirm every voter shows as credited.")


if __name__ == "__main__":
    main()
