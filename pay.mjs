#!/usr/bin/env node
// pay.mjs - sign and send the batch files that voter_payout.py wrote.
//
// Runs on your own machine. The key is opened from an encrypted keystore with a passphrase
// (typed at a hidden prompt, or read from --passphrase-file), stays in the SDK's WebAssembly
// memory, and is wiped on exit. Nothing is sent unless
// you pass --send and then type PAY (or pass --yes for a scheduled run).
//
//   node pay.mjs new-account --keystore payout.irks --passphrase-file pass.txt
//   node pay.mjs import-account --keystore validator.irks --expect tice1...   # asks for the phrase, hidden
//   node pay.mjs send --keystore payout.irks --passphrase-file pass.txt \
//        --from tice1... payout-<validator>-<interval>-batch01.csv [batch02.csv ...]   # dry run
//   ... add --send to sign and send.
//
// Every signed transaction is written to <batch>.sent.json before it is submitted. If a run is
// interrupted, the next run resends that same signed transaction instead of building a new one,
// so a batch can never be paid twice. The journal holds the batch file's SHA-256: a file changed
// after it was signed is refused.
//
// Before signing, each batch's recipients are read again at the relay: a relay refuses a transfer
// whose recipients' balance rows, with the payer's own (at most half counted), pass 4,096
// (indexer.md section 6.8). Such a batch is not signed. A refused batch uses no nonce and does not
// stop the batches after it; run voter_payout.py again to plan what is still owed. A payment counts
// only when the indexer finds its transaction id in a block.
import { readFileSync, writeFileSync, existsSync, openSync, fsyncSync, closeSync, renameSync } from "node:fs";
import { createHash } from "node:crypto";
import { createInterface } from "node:readline/promises";
import { IceRootError, Mnemonic, init } from "@iceroot-network/sdk";
import { encrypt, decrypt } from "@iceroot-network/sdk/keystore";
import { FeeSchedule, IdBuilder, IdChain, IdKey, IdRelay, Root, initId, profiles } from "@iceroot-network/sdk/id";

const NETWORKS = {
  testnet: { relay: "http://127.0.0.1:17669/api", profile: () => profiles.idTestnet(),
             chainId: "17668", genesisHash: "355df584875be7a1f2d5c581afc3e6cb161e70fc9ea114922336139c16a9f454" },
  devnet: { relay: "https://api-devnet.iceroot.com/api",
            profile: (o) => profiles.idDevnet({ relays: [o.relay] }) },
};
const MAX_OUTPUTS = 256;
const ROW_LIMIT = 4096;
const DEFAULT_INDEXER = "https://api-testnet.iceroot.com/indexer/api";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function parseArgs(argv) {
  const o = { _: [], network: "testnet", index: 0, memo: "", send: false, yes: false, indexer: DEFAULT_INDEXER };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    const val = () => { if (i + 1 >= argv.length) die(`${a} needs a value`); return argv[++i]; };
    if (a === "--keystore") o.keystore = val();
    else if (a === "--passphrase-file") o.passFile = val();
    else if (a === "--network") o.network = val();
    else if (a === "--relay") o.relay = val();
    else if (a === "--from") o.from = val();
    else if (a === "--index") { o.index = Number(val()); o.indexGiven = true; }
    else if (a === "--expect") o.expect = val();
    else if (a === "--memo") o.memo = val();
    else if (a === "--indexer") o.indexer = val().replace(/\/+$/, "");
    else if (a === "--send") o.send = true;
    else if (a === "--yes") o.yes = true;
    else if (a.startsWith("--")) die(`unknown option ${a}`);
    else o._.push(a);
  }
  if (!NETWORKS[o.network]) die(`--network must be one of ${Object.keys(NETWORKS).join(", ")}`);
  o.relay ??= NETWORKS[o.network].relay;
  return o;
}
function die(msg) { console.error(`error: ${msg}`); process.exit(2); }
function readHidden(prompt) {                 // reads a line from the terminal without echoing it
  if (!process.stdin.isTTY) die("this needs a terminal: run the command yourself in a terminal window");
  return new Promise((resolve) => {
    const chars = [];
    process.stdout.write(prompt);
    process.stdin.setRawMode(true); process.stdin.setEncoding("utf8"); process.stdin.resume();
    const finish = () => {
      process.stdin.setRawMode(false); process.stdin.pause(); process.stdin.removeListener("data", onData);
      process.stdout.write("\n"); const v = chars.join(""); chars.length = 0; resolve(v);
    };
    const onData = (s) => {
      for (const ch of s) {
        if (ch === "\r" || ch === "\n") return finish();
        if (ch === "\u0003") { process.stdin.setRawMode(false); process.stdout.write("\n"); process.exit(130); }
        if (ch === "\u007f" || ch === "\b") { chars.pop(); continue; }
        chars.push(ch);
      }
    };
    process.stdin.on("data", onData);
  });
}
async function readPass(file, { confirm = false } = {}) {
  if (file) {
    const p = readFileSync(file, "utf8").replace(/\r?\n$/, "");
    if (!p) die("the passphrase file is empty");
    return p;
  }
  const p = await readHidden(confirm ? "New keystore passphrase: " : "Keystore passphrase: ");
  if (!p) die("empty passphrase");
  if (confirm && (await readHidden("Repeat the passphrase: ")) !== p) die("the two passphrases differ; nothing was written");
  return p;
}
function writeDurable(path, text) {           // write, fsync, rename: survives a crash
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, text, { mode: 0o600 });
  const fd = openSync(tmp, "r"); fsyncSync(fd); closeSync(fd);
  renameSync(tmp, path);
}
function digest(file) { return createHash("sha256").update(readFileSync(file)).digest("hex"); }
function readBatch(file) {
  const lines = readFileSync(file, "utf8").split(/\r?\n/).filter((l) => l.trim());
  if (lines[0]?.trim() !== "recipient,amount_root") die(`${file}: not a batch file (header recipient,amount_root)`);
  const outputs = lines.slice(1).map((l, n) => {
    const [address, amount] = l.split(",").map((s) => s.trim());
    if (!address || !amount) die(`${file}: line ${n + 2} is incomplete`);
    return { address, amount: Root.parse(amount) };
  });
  if (!outputs.length) die(`${file}: no recipients`);
  if (outputs.length > MAX_OUTPUTS) die(`${file}: ${outputs.length} recipients, a transfer holds at most ${MAX_OUTPUTS}`);
  if (new Set(outputs.map((x) => x.address)).size !== outputs.length) die(`${file}: a recipient appears twice`);
  return outputs;
}

async function connect(o) {
  const net = NETWORKS[o.network];
  const profile = net.profile(o);
  const relay = await IdRelay.connect(profile, o.relay);
  const live = relay.configuration;
  if (net.chainId && (String(live.chain_id) !== net.chainId || live.genesis_hash !== net.genesisHash))
    die(`the relay at ${o.relay} is on chain ${live.chain_id} / ${live.genesis_hash}, not ${o.network}`);
  const chain = IdChain.load(profile, { name: live.network, chainId: Number(live.chain_id), hrp: live.hrp,
    genesisHash: live.genesis_hash, epoch: live.epoch, token: live.token, slip44: 1 });
  return { relay, chain, profile };
}

async function newAccount(o) {
  if (!o.keystore) die("--keystore is required");
  if (existsSync(o.keystore)) die(`${o.keystore} exists; refusing to overwrite it`);
  const pass = await readPass(o.passFile, { confirm: true });
  const profile = NETWORKS[o.network].profile(o);
  const phrase = Mnemonic.generate();
  const words = typeof phrase === "string" ? phrase : new TextDecoder().decode(phrase);
  writeDurable(o.keystore, Buffer.from(encrypt(words, pass, "desktop")).toString("base64") + "\n");
  const key = IdKey.fromPhrase(phrase, profile, { index: o.index });
  try {
    const hrp = profile.chain?.hrp ?? "tice";
    console.log(`Payout account: ${key.address(hrp)}`);
  } finally { key.release(); }
  console.log("\nRecovery phrase. Write it on paper now; it is shown once and never stored in clear:\n");
  console.log(`  ${words}\n`);
  console.log(`Keystore written to ${o.keystore} (mode 0600). Keep only a day's payouts on this account.`);
}

// Stores an existing account (for example the validator account) in a keystore. The phrase is typed
// at a hidden prompt and never printed; the keystore is written only if the phrase opens --expect.
async function importAccount(o) {
  if (!o.keystore) die("--keystore is required");
  if (!o.expect) die("--expect <address> is required: the address this phrase must open");
  if (existsSync(o.keystore)) die(`${o.keystore} exists; refusing to overwrite it`);
  const profile = NETWORKS[o.network].profile(o);
  const hrp = o.expect.split("1")[0];
  console.log("Type or paste the recovery phrase on ONE line, then press Enter. Nothing is shown while you type.");
  const text = (await readHidden("Recovery phrase: ")).trim().toLowerCase().split(/\s+/).join(" ");
  const n = text ? text.split(" ").length : 0;
  if (![18, 21, 24].includes(n)) die(`that was ${n} words; a recovery phrase has 18, 21 or 24. Nothing was written.`);
  const enc = new TextEncoder();
  const indexes = o.indexGiven ? [o.index] : [...Array(10).keys()];
  let found = -1;
  for (const i of indexes) {
    let key;
    try { key = IdKey.fromPhrase(enc.encode(text), profile, { index: i }); }
    catch (e) { die(`the phrase was refused (${e.code ?? e.message}). Nothing was written.`); }
    try { if (key.address(hrp) === o.expect) { found = i; break; } } finally { key.release(); }
  }
  if (found < 0) die(`this phrase does not open ${o.expect} at account index ${indexes.join(", ")}. Nothing was written.`);
  console.log(`The phrase opens ${o.expect} (account index ${found}).`);
  const pass = await readPass(o.passFile, { confirm: true });
  writeDurable(o.keystore, Buffer.from(encrypt(enc.encode(text), enc.encode(pass), "desktop")).toString("base64") + "\n");
  console.log(`Keystore written to ${o.keystore} (mode 0600).${found ? ` Pass --index ${found} to send.` : ""}`);
}

async function loadKey(o, profile) {
  if (!o.keystore) die("--keystore is required");
  const stored = readFileSync(o.keystore, "utf8").trim();
  let opened;
  try { opened = decrypt(Buffer.from(stored, "base64"), await readPass(o.passFile)); }
  catch (e) { die(e.code === "WrongPasswordOrCorrupt" ? "wrong passphrase (or the keystore was changed); nothing was signed" : `cannot open the keystore (${e.code ?? e.message})`); }
  return IdKey.fromPhrase(opened.phrase, profile, { index: o.index });   // wipes opened.phrase
}

async function submitOnce(relay, hex, id) {
  let answer;
  try { answer = await relay.request("submit", { transactions: [hex] }); }
  catch (e) {
    const clear = e instanceof IceRootError && (e.code === "RateLimited" ||
      (e.code === "Node" && typeof e.details?.status === "number" && e.details.status >= 400 && e.details.status < 500));
    return clear ? { refused: `${e.code}: ${e.message}` } : { unknown: `${e.code ?? e.name}: ${e.message}` };
  }
  if (answer.accepted.some((x) => x.hash === id)) return { ok: true };
  const invalid = answer.invalid.find((x) => x.index === 0);
  const refusal = invalid?.error?.details?.refusal;
  if ((refusal === "already_in_pool" || refusal === "already_confirmed") && invalid.transaction_identifier?.hash === id) return { ok: true };
  const excess = answer.excess.find((x) => x.transaction_identifier.hash === id);
  if (excess) return { refused: `excess: ${JSON.stringify(excess)}` };
  if (invalid) return { refused: JSON.stringify(invalid.error) };
  return { unknown: "no verdict for this transaction" };
}

async function waitNonce(relay, address, nonce) {
  for (let i = 0; i < 120; i++) {                          // about 5 minutes
    const d = await relay.request("accountDetails", { address });
    if (BigInt(d.nonce) >= nonce) return true;
    await sleep(2500);
  }
  return false;
}

// The block that holds transaction `id`, as the indexer sees it (indexer.md sections 2.1 and 6.8),
// or null when it has not found it within about 3 minutes.
async function inBlock(indexer, id) {
  for (let i = 0; i < 36; i++) {
    try {
      const r = await fetch(`${indexer}/search/transactions`, { method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ network_identifier: { blockchain: "iceroot", network: "testnet" }, transaction_identifier: { hash: id } }) });
      if (r.ok) {
        const d = await r.json();
        if (d.total_count >= 1) return d.transactions?.[0]?.block_identifier?.index ?? "?";
      }
    } catch { /* the indexer may be busy: ask again */ }
    await sleep(5000);
  }
  return null;
}

// Balance rows of the batch as a relay counts them: each recipient's balances once, and the
// payer's own for at most half of the limit.
async function batchRows(relay, own, outputs) {
  let rows = Math.min(own, ROW_LIMIT / 2), largest = 0;
  for (const x of outputs) {
    const b = await relay.request("accountBalance", { address: x.address });
    const n = (b.balances ?? []).length;
    rows += n; largest = Math.max(largest, n);
    await sleep(350);                                      // stay under 3 requests a second
  }
  return { rows, single: Math.min(own, ROW_LIMIT / 2) + largest };
}

const readJournal = (b) => (existsSync(b.journal) ? JSON.parse(readFileSync(b.journal, "utf8")) : null);

async function send(o) {
  if (!o.from) die("--from <payout address> is required: the account the batches must be paid from");
  if (!o._.length) die("name at least one batch file");
  const batches = o._.map((f) => ({ file: f, outputs: readBatch(f), journal: `${f}.sent.json`, digest: digest(f) }));
  for (const b of batches) {
    const j = readJournal(b);
    if (j?.digest && j.digest !== b.digest) die(`${b.file} changed after it was signed as ${j.id}: it is not the batch in ${b.journal}`);
  }
  const { relay, chain, profile } = await connect(o);
  const key = await loadKey(o, profile);
  try {
    const address = key.address(chain.hrp);
    if (address !== o.from) die(`the keystore opens ${address}, not the payout address ${o.from}`);
    const fees = FeeSchedule.fromNextBlockFees(await relay.request("networkFees", {}));
    const details = await relay.request("accountDetails", { address });
    const bal = await relay.request("accountBalance", { address });
    const balance = BigInt(bal.balances.find((b) => b.currency?.symbol?.endsWith("ROOT"))?.value ?? 0);
    const own = (bal.balances ?? []).length;
    // New transfers take nonces after the pool's and after any signed journal entry that may still
    // be waiting, so a resent transaction and a new one never share a nonce. A refused one used none.
    let next = BigInt(details.mempool_nonce);
    for (const b of batches) {
      const j = readJournal(b);
      if (j && j.state !== "confirmed" && j.state !== "refused" && BigInt(j.nonce) > next) next = BigInt(j.nonce);
    }
    console.log(`Network ${chain.name ?? o.network}, relay ${o.relay}, indexer ${o.indexer}`);
    console.log(`Paying from ${address}, balance ${Root.format(balance)} ROOT, ${own} balance row(s) of its own\n`);
    const plan = [];
    let need = 0n;
    for (const b of batches) {
      const total = b.outputs.reduce((s, x) => s + x.amount, 0n);
      const j = readJournal(b);
      if (j) {
        console.log(`${b.file}: already signed as ${j.id} (nonce ${j.nonce}), state ${j.state}`);
        plan.push({ ...b, j, total });
        continue;
      }
      const r = await batchRows(relay, own, b.outputs);
      const draft = IdBuilder.create(chain, fees, address, next + 1n, { memo: o.memo }).transfer(b.outputs);
      const over = r.rows > ROW_LIMIT;
      console.log(`${b.file}: ${b.outputs.length} recipients, ${Root.format(total)} ROOT, fee ${Root.format(draft.summary.fee)} ROOT, ` +
        `${r.rows} balance rows${over ? ` (OVER the limit of ${ROW_LIMIT}: will not be signed)` : ""}`);
      if (!over) need += total + draft.summary.fee;
      plan.push({ ...b, total, over, single: r.single });
    }
    if (need > balance) die(`the balance (${Root.format(balance)} ROOT) does not cover these payouts and fees (${Root.format(need)} ROOT)`);
    console.log(`\nNew to sign: ${Root.format(need)} ROOT in all (amounts and fees). Balance after: ${Root.format(balance - need)} ROOT`);
    if (!o.send) { console.log("\nDry run: nothing was signed or sent. Add --send to pay."); return; }
    if (!o.yes) {
      const rl = createInterface({ input: process.stdin, output: process.stdout });
      const answer = (await rl.question("\nType PAY to sign and send these transfers: ")).trim();
      rl.close();
      if (answer !== "PAY") { console.log("Nothing sent."); return; }
    }
    const problems = [];
    for (const p of plan) {
      let j = p.j;
      if (j?.state === "confirmed") continue;
      if (j?.state === "refused") { problems.push(`${p.file}: refused earlier (${j.reason}); plan again with voter_payout.py`); continue; }
      if (!j && p.over) {
        problems.push(`${p.file}: not signed, its recipients hold more than ${ROW_LIMIT} balance rows` +
          (p.single > ROW_LIMIT ? " and one of them is over the limit alone" : ": plan again, voter_payout.py splits it"));
        continue;
      }
      if (!j) {
        // The nonce is taken here, when the batch is signed: a batch refused before it keeps its nonce free.
        const draft = IdBuilder.create(chain, fees, address, next + 1n, { memo: o.memo }).transfer(p.outputs);
        const tx = draft.sign(key);
        j = { id: draft.id, nonce: String(next + 1n), hex: tx.hex, recipients: p.outputs.length, digest: p.digest,
              total: Root.format(p.total), state: "signed", at: new Date().toISOString() };
        writeDurable(p.journal, JSON.stringify(j, null, 1));   // stored before it is sent
      }
      const r = await submitOnce(relay, j.hex, j.id);
      if (r.refused) {
        j.state = "refused"; j.reason = r.refused; writeDurable(p.journal, JSON.stringify(j, null, 1));
        problems.push(`${p.file}: refused by the relay (${r.refused}). Its nonce stays free; later batches go on.`);
        continue;
      }
      if (BigInt(j.nonce) > next) next = BigInt(j.nonce);
      if (r.unknown) die(`${p.file}: outcome unknown (${r.unknown}). Run again: it resends the same signed transaction ${j.id}.`);
      process.stdout.write(`${p.file}: sent ${j.id}, waiting for a block... `);
      if (!(await waitNonce(relay, address, BigInt(j.nonce)))) die("not in a block after 5 minutes; run again later to resend the same transaction");
      const block = await inBlock(o.indexer, j.id);
      if (block === null) {
        j.state = "nonce-used"; writeDurable(p.journal, JSON.stringify(j, null, 1));
        problems.push(`${p.file}: the nonce was used but the indexer does not show ${j.id} in a block yet; check it before paying again`);
        console.log("nonce used, not yet seen by the indexer");
        continue;
      }
      j.state = "confirmed"; j.block = block; writeDurable(p.journal, JSON.stringify(j, null, 1));
      console.log(`in block ${block}`);
    }
    if (problems.length) {
      console.log("\nNot all batches were paid:");
      for (const m of problems) console.log(`  - ${m}`);
      process.exitCode = 1;
    } else console.log("\nDone: every batch is in a block. Check the total with voter_payout.py --refresh, or the indexer's /validator/sharing.");
  } finally { key.release(); }
}

await init();
await initId();
const [cmd, ...rest] = process.argv.slice(2);
const o = parseArgs(rest);
if (cmd === "new-account") await newAccount(o);
else if (cmd === "import-account") await importAccount(o);
else if (cmd === "send") await send(o);
else die("usage: pay.mjs new-account|import-account|send [options] (see the top of this file)");
