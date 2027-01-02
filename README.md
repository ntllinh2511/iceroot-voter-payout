# voter-payout

Community tool for IceRoot validators that declare reward sharing (`SHARE_DECLARE`). It works out what each voter is still owed for an interval, then pays it in transfers of up to 256 recipients. Voters can use it too, to check what a validator owed them and what they received.

Not an official IceRoot or Mono Labs product. It never asks for a recovery phrase in a web page or anywhere else; the signer reads an encrypted keystore on your own machine.

| File | What it does | Needs a key |
|---|---|---|
| `voter_payout.py` | Plans the payout: reads the indexer's measurement and writes CSV batch files. Also has voter mode. | No |
| `pay.mjs` | Signs and sends the batch files with the official TypeScript SDK. Dry run by default. | Yes (payout account) |

## Tiếng Việt (tóm tắt)
Công cụ cộng đồng cho validator IceRoot có khai báo chia thưởng (`SHARE_DECLARE`). Đây không phải sản phẩm chính thức của IceRoot hay Mono Labs.
- `voter_payout.py` (chỉ đọc, không cần key): tính mỗi người bầu còn được nhận bao nhiêu trong một kỳ, theo đúng số liệu của indexer mà explorer dùng. Kết quả là các file CSV, mỗi file tối đa 256 người nhận, kèm ước tính phí. Công cụ đọc số loại token mà từng người nhận đang giữ và chia nhóm sao cho không vượt giới hạn 4.096 của relay; người giữ quá nhiều token để có thể trả bằng giao dịch được tách riêng và ghi rõ. Người bầu dùng `--voter <địa chỉ>` để tự kiểm tra mình đã được trả đủ chưa.
- `pay.mjs`: ký và gửi các file đó bằng SDK TypeScript chính thức, ngay trên máy bạn.
  - Mặc định chỉ chạy thử. Muốn gửi thật phải thêm `--send` rồi gõ `PAY`.
  - Mỗi giao dịch đã ký được lưu lại trước khi gửi, nên bị ngắt giữa chừng cũng không trả trùng.
  - Trước khi ký, công cụ kiểm tra lại số loại token của người nhận. Một nhóm bị từ chối thì các nhóm sau vẫn được gửi. Chỉ tính là đã trả khi indexer thấy giao dịch trong block.
  - Dùng một **ví trả thưởng riêng**, chỉ nạp đủ tiền trả trong ngày. Không dùng ví validator.
- Công cụ không bao giờ hỏi recovery phrase trên trang web nào. Đừng nhập recovery phrase vào bất cứ đâu ngoài wallet của bạn.

## How the numbers are found
The amounts come from the indexer's own measurement, `/validator/sharing` (`docs/spec/indexer.md` section 6). The explorer and wallets show this same measurement, so a payout made from the plan is what they count as received. The tool does not recompute anything that could drift from it.

1. Reads the validator's terms: payout address, share and interval.
2. Picks the interval to pay. By default this is the newest one still `settling`, whose receipt window is still open.
3. Finds the accounts that may have carried vote weight in it: current voters from the relay, plus past voters from the vote history.
   - It skips accounts that only voted after the interval, and accounts that had moved their vote away before it.
   - On `frostbyte` this skipped 234 of 1,594 accounts. Every skipped account that was spot-checked had an expected share of 0.
4. Reads `expected` and `credited` for each remaining voter.
   - One heavy read at a time.
   - Progress is cached in `~/.cache/voter-payout/`, so an interrupted run resumes where it stopped.
5. Splits what is still owed into batches of at most 256 recipients whose balance rows stay under the relay's limit.
   - A relay refuses a transfer (`too_many_balance_rows`) when its recipients' balances (one row per asset each holds) plus the payer's own (counted for at most half) pass 4,096 (`docs/spec/assets.md` section 13, `docs/spec/indexer.md` section 6.8). Anyone can send a voter assets, so a group that passed last time can fail today.
   - The planner reads every recipient's balances from the relay and packs batches to stay under `--row-budget` (default 3,584, leaving room below 4,096).
   - A voter who holds too many assets to be paid by any transfer is left out and listed, with the advice to burn or send away some assets. That voter stays a public shortfall until then.
   - Each batch is priced with the relay's live fee schedule.
   - It flags payouts smaller than the fee their output adds, about 0.00075 tROOT.
   - It checks that the payout address can cover the amounts and fees.

## Install
- Python 3.9 or later, standard library only, for `voter_payout.py`.
- For `pay.mjs`: Node.js 22 or later and the IceRoot TypeScript SDK.
  - The SDK has no published release yet, so build its tarball as the SDK's README describes (`npm run pack`).
  - Then run `npm install <path>/iceroot-network-sdk-0.1.0.tgz` in this folder.

## Plan a payout (validators)
```bash
python3 voter_payout.py <validator> --out ~/payouts            # newest settling interval
python3 voter_payout.py <validator> --max-voters 20            # quick trial
python3 voter_payout.py <validator> --min-payout 0.00075       # leave out payouts smaller than their fee
python3 voter_payout.py <validator> --indexer http://127.0.0.1:17670/api --delay 0   # your own indexer
```
Output in `--out`:
- `payout-<validator>-<interval>-voters.csv`: every voter, with expected, credited, remaining, action, and why it was measured.
- `payout-<validator>-<interval>-batchNN.csv`: one file per transfer, with recipient and amount. If a batch of that interval was already signed, a new plan is written as `payout-<validator>-<interval>-r2-batchNN.csv` (r3, ...), so a new plan never takes the name of a signed batch. Unsigned files of an earlier plan are replaced.
- The voters file has a `balance_rows` column, and the summary shows each batch's rows.

## Sign and send
Use **a separate payout account** that holds about one day of payouts. Keep the validator account's key off the server, as the IceRoot docs advise; declare the payout account in your `SHARE_DECLARE`.

```bash
# once: create the payout account (shows the recovery phrase once; write it on paper)
node pay.mjs new-account --keystore payout.irks --passphrase-file payout-pass.txt

# dry run: builds every transfer, shows recipients, amounts, fees and the balance after; signs nothing
node pay.mjs send --keystore payout.irks --passphrase-file payout-pass.txt --from <payout address> ~/payouts/payout-*-batch*.csv

# pay: add --send, then type PAY (or add --yes in a scheduled job)
node pay.mjs send ... --send

# check: every voter should now show as credited
python3 voter_payout.py <validator> --refresh
```

**Passphrase at a prompt.** Leave out `--passphrase-file` and `new-account`, `import-account` and `send` ask for the passphrase at a hidden terminal prompt. Then no file on the machine can unlock the key, and nothing can be signed unless you are there to type it. Keep `--passphrase-file` only for a scheduled job, with a payout account that holds a day's payouts.

**An existing account.** To pay from an account you already have (for example while terms still name the validator account, which you cannot change for the current and next interval):

```bash
# asks for the recovery phrase at a hidden prompt; writes the keystore only if the phrase opens --expect
node pay.mjs import-account --keystore account.irks --expect <address>
```

It tries account indexes 0–9 and tells you which one matched (pass `--index N` to `send` if it is not 0). The phrase is never printed or written in clear. A validator account's key on a server can sign more than payouts (for example a resignation), so prefer a separate payout account, and keep this to a test network or a short transition.

Safety:
- It refuses a keystore that does not open the `--from` address, and a wrong passphrase, before anything is signed.
- It refuses a relay on another chain; testnet is pinned to chain 17668 and its genesis hash.
- It refuses a balance that does not cover the amounts and fees.
- It refuses a batch with more than 256 recipients or a duplicate recipient.
- **Balance rows are read again before signing.** A batch whose recipients now pass 4,096 rows is not signed; plan again and the planner splits it.
- **A refused batch does not stop the others.** The nonce is taken when a batch is signed, so a batch the relay refuses leaves its nonce free for the next one. The run ends with a list of what was not paid (exit status 1).
- **A payment counts only when it is in a block.** After the account's nonce moves, the indexer is asked for the transaction id (`/search/transactions` with `transaction_identifier`); the journal records the block. `--indexer` points it at your own indexer.
- **A batch file cannot change under its journal.** The journal holds the file's SHA-256; a file that changed after it was signed is refused.
- **No double payment.** Each signed transaction is written to `<batch>.sent.json` before it is sent. After a crash or a lost answer, the next run resends that same signed transaction instead of building a new one, and new transfers never reuse its nonce. A batch marked `confirmed` is never sent again.
- The key stays in the SDK's WebAssembly memory and is wiped when the run ends.

`--network devnet` runs the same flow against the public devnet.

## Check your payouts (voters)
```bash
python3 voter_payout.py --voter <your address>                    # every validator in your latest vote
python3 voter_payout.py --voter <your address> frostbyte --days 90
```
For each validator this shows its terms and, over the closed intervals of the window, what you were owed, what you received and the shortfall. It also shows what is still payable for intervals whose receipt window is open. No key, no account, read-only.

## Speed
Each voter costs one heavy read of `/validator/sharing`, and each client may run one at a time. Measured on 29 December 2026 for `frostbyte`, 1,360 voters:

| Indexer | Per voter | All 1,360 voters |
|---|---|---|
| Public (`api-testnet.iceroot.com`, `--delay 1`) | about 3.5 s | about 80 min |
| Your own, on the same machine (`--delay 0`) | about 0.65 s | 14 min |

Most of the time is the indexer's own work per voter, so your own indexer is about 5 times faster, not instant. A route that returns every voter of an interval in one request would remove the wait for everyone; see heartwood-core#313. An interrupted run resumes from its cache.

Every full run checks that the voters' expected shares add up exactly to the interval's expected total. For `frostbyte` they matched to the base unit, so no voter was missed.

## Tested
- Planning: on testnet against `frostbyte` (fully paid) and `seijaku` (unpaid). Fee estimates matched real 78-output and 256-output payouts exactly.
- Signing: on the public devnet, 300 recipients in two transfers (256 + 44). Every recipient was paid the exact amount.
  - A run interrupted after signing resent the same transaction on the next run.
  - A third run sent nothing.
  - The wrong keystore, a wrong confirmation word and the dry run all sent nothing.

- Balance rows (January 2027): the batching was tested offline with a fake API (300 voters; ten holding 600 assets; one holding 5,000; a payer holding 5,000), and the relay read on testnet with a throwaway account. Used for real payouts of budfoxpro since December 2026.

## Limits
- Pay before the receipt window closes, one interval after the interval ends. Later payments credit nothing.
- Leaving out small payouts with `--min-payout` shows on the explorer as a shortfall.
- Fee estimates in the planner assume the payout account has sent before; the first transfer of an account is about 0.03 tROOT dearer because it carries the public key. `pay.mjs` uses the SDK's exact fee.

MIT licence.
