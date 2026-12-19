# Vacua Bridge audit

Date: 2026-12-19
Scope: `src/common/BridgeBase.sol`, `src/source/BridgeVault.sol`,
`src/destination/BridgeMinter.sol`, `src/destination/WrappedToken.sol`,
`src/validators/ValidatorSet.sol`, `src/libraries/BridgeTypes.sol` and
`script/Deploy.s.sol`.

This was a read-only audit. No contract, script, workflow or deployment file was
changed. New repro tests live in `test/BridgeAudit.t.sol`. They prove current
behavior and pass on the current code; they are not fix tests.

Severity scale: **High** = realistic direct loss or permanent lock; **Medium** =
security control bypass, constrained loss or recoverable/operational lock;
**Low** = narrow edge case or missing operational guard; **Info** = hardening
note with no direct loss path.

No critical or high finding was found.

## Findings

### AUD-01 — Rate-limit window change bypasses the 24-hour delay (Medium)

Location: `src/common/BridgeBase.sol`, `setRateLimit` and `_setRateLimit`.

`setRateLimit` schedules a change only when `capacity > rateCapacity`. Any
capacity equal to or below the current capacity is applied immediately,
including a shorter `window`. A shorter window refills the bucket faster. For
example, changing `rateWindow` from one day to one second while keeping the same
capacity increases the sustained outflow rate by 86,400 times in one
transaction, without the `RATE_LIMIT_CHANGE_DELAY`.

Evidence: `test_audit_rateLimitWindowChangeBypassesDelay` sets a 10 ether daily
cap, drains it, changes the window to one second with the same capacity, warps
one second, and mints another 10 ether. The window change is immediate and
`pendingRateEffectiveAt()` stays zero.

Suggested fix: schedule any change that increases the refill rate, not only a
change that increases `capacity`. Treat a shorter `window` (and equal capacity)
as looser; keep only cap decreases with an equal or longer window immediate.
Also check the new capacity/window pair or refill rate before applying.

### AUD-02 — Rate-limit overflow can brick inbound flow and block repair (Medium)

Location: `src/common/BridgeBase.sol`, `rateAvailable` and `_setRateLimit`.

`rateAvailable` computes `rateCapacity * elapsed` with checked arithmetic. A
large capacity accepted by `setRateLimit` (for example
`type(uint256).max / 2 + 1`) overflows after two seconds. After the overflow,
`rateAvailable`, inbound mint/unlock and every immediate `setRateLimit` call
that recomputes the bucket revert. The admin cannot lower the limit because the
lowering path also calls `rateAvailable`. Only redeployment recovers the leg.

Evidence: `test_audit_rateLimitOverflowBricksInboundRepair` schedules and
activates the large capacity, warps two seconds, proves `rateAvailable()`
reverts, and proves `setRateLimit(1 ether, WINDOW)` also reverts.

Suggested fix: reject capacities above a safe bound at construction and in
`setRateLimit`/`activateRateLimit`, or compute the refill without overflow
using a scaled division or `Math.mulDiv`. Add a test that a valid lower limit
always repairs the bucket.

### AUD-03 — Reset remote bridge leaves old processed nonces blocking the replacement (Medium)

Location: `src/common/BridgeBase.sol`, `resetRemoteBridge` and `processedNonces`.

`processedNonces` is keyed only by `nonce`, while `resetRemoteBridge` lets the
admin bind a replacement remote contract when no funds are at risk. A new
contract starts its outbound `nextNonce` at zero. Its first message with nonce
zero collides with an old processed nonce from the previous remote and reverts
with `NonceAlreadyProcessed(0)`.

Evidence: `test_audit_resetRemoteCollidesWithProcessedNonce` unlocks nonce zero,
resets the remote to a replacement contract, locks new funds, and shows the
replacement remote's nonce-zero unlock reverts.

Suggested fix: namespace the replay registry by remote bridge
(`processedNonces[remoteBridge][nonce]`), or reset the registry only as part of
a documented migration that also proves no old messages remain valid. Add a
migration test with a new remote starting at nonce zero.

### AUD-04 — A second validator rotation drops the first grace set early (Medium)

Location: `src/validators/ValidatorSet.sol`, `_setValidators` and `isGraceValidator`.

`_previousEpochOf` and `previousEpochValidUntil` track only one previous set.
If the owner rotates twice within `EPOCH_GRACE_PERIOD`, validators from the
first replaced set are checked against `epoch - 1` and immediately rejected,
even though 24 hours have not passed since they were removed. A pending unlock
signed just before the first rotation then fails instead of using its promised
grace window.

Evidence: `test_audit_secondRotationDropsGraceWindowEarly` signs an unlock,
rotates once, waits one hour (still inside the first grace window), rotates
again, and shows the old signature reverts with `SignerNotValidator`.

Suggested fix: keep a per-epoch grace record (epoch validators, threshold and
expiry) for each rotation, or reject a rotation while an earlier grace window
is still open unless the admin explicitly cancels it. Add a two-rotation test.

### AUD-05 — Deploy script truncates `ADMIN_DELAY` (Medium)

Location: `script/Deploy.s.sol`, `deploySource` and `deployDestination`.

Both functions cast `vm.envUint("ADMIN_DELAY")` to `uint48` without a range
check. Solidity explicit casts truncate silently. A value of `2^48` becomes
zero, deploying the bridge with no default-admin transfer delay and defeating
the delay that protects admin hand-over.

Evidence: `test_audit_deployTruncatesAdminDelay` sets `ADMIN_DELAY` to `2^48`,
runs `deployDestination`, and observes `defaultAdminDelay() == 0`.

Suggested fix: read into `uint256`, require `value <= type(uint48).max` (and a
documented minimum delay), then cast. Apply the same guard to both deploy
functions.

### AUD-06 — Deploy script truncates `WRAPPED_DECIMALS` (Medium)

Location: `script/Deploy.s.sol`, `deployDestination`.

`WRAPPED_DECIMALS` is cast to `uint8` before the optional canonical-token check
and before token creation. A value of 256 becomes zero, so the script deploys a
zero-decimal wrapped token and logs `initDecimals(0)`. If the canonical token
check is not configured on the destination chain, the wrong scale is not
caught at deploy time.

Evidence: `test_audit_deployTruncatesWrappedDecimals` sets `WRAPPED_DECIMALS`
to 256 and observes `wrapped.decimals() == 0` after deployment.

Suggested fix: range-check `WRAPPED_DECIMALS` as a `uint256` against 0–255
before casting, and reject values outside the range. Keep the canonical
decimals comparison before `vm.startBroadcast`.

### AUD-07 — Rescue functions emit no bridge event (Low)

Location: `src/source/BridgeVault.sol`, `rescueSurplus` and `rescueToken`.

Both admin rescue functions move tokens but emit no event from the vault. Only
the token's own `Transfer` event records the movement, which does not identify
the rescue action or the admin decision.

Evidence: `test_audit_rescuePathsEmitNoBridgeEvents` records logs for both
rescue calls and finds no log emitted by the vault address.

Suggested fix: emit `SurplusRescued(to, amount)` and
`TokenRescued(address(other), to, amount)` after each successful transfer so
monitoring and incident review can see admin rescues.

### AUD-08 — Inbound messages accept a zero sender (Low)

Location: `src/common/BridgeBase.sol`, `_consumeInbound`.

The inbound check validates recipient, amount, route, nonce and signatures, but
does not reject `t.sender == address(0)`. A quorum-signed message with a zero
sender executes normally even though no source `lock` or `burn` can have zero
`msg.sender`.

Evidence: `test_audit_inboundZeroSenderAccepted` signs a transfer with
`sender = address(0)`, mints it on the destination, and observes the wrapped
balance and processed nonce.

Suggested fix: add `if (t.sender == address(0)) revert ZeroAddress();` to
`_consumeInbound` and add a negative test.

### AUD-09 — `initDecimals` is repeatable after validation (Info)

Location: `src/destination/BridgeMinter.sol`, `initDecimals`.

`initDecimals` writes `decimalsValidated = true` without checking whether it is
already true. The wrapped decimals are immutable and a mismatch still reverts,
so this cannot change the scale or mint unbacked supply. It can emit repeated
`DecimalsValidated` events and makes the initializer look non-one-shot.

Evidence: `test_audit_initDecimalsRepeatable` calls `initDecimals(18)` after
setup already validated 18 decimals and observes success and a new event.

Suggested fix: reject a second call with an `AlreadyInitialized` error, or
document the repeat behavior and avoid emitting a duplicate event.

### AUD-10 — Vault constructor accepts a non-contract token address (Low)

Location: `src/source/BridgeVault.sol`, constructor; related deploy guard in
`script/Deploy.s.sol`.

The constructor rejects only `address(0)` for `token_`. A non-contract address
or wrong token address is accepted, creating a vault whose `token.balanceOf`
call reverts on every lock. `deploySource` only calls `decimals()` on the token
after `vm.stopBroadcast`, so a misconfigured token is not checked before the
deployment block completes.

Evidence: `test_audit_vaultAcceptsNonContractToken` deploys a vault with an EOA
as `token`, confirms the constructor succeeds, and shows `lock` reverts.

Suggested fix: reject a token with `token_.code.length == 0` in the constructor,
and in `deploySource` read and check the canonical token address and
`decimals()` before `vm.startBroadcast`.

## Checks that passed review

- Access control: `setRemoteBridge`, `resetRemoteBridge`, `unpause`,
  `setRateLimit`, `activateRateLimit`, `cancelRateLimitChange`, `initDecimals`,
  `rescueSurplus` and `rescueToken` are admin-only; `pause` is pauser-only;
  `ValidatorSet.setValidators` is owner-only via `Ownable2Step`;
  `renounceOwnership` is disabled; `WrappedToken.mint`/`burn` are bridge-only.
- Quorum: zero threshold, threshold above count, duplicate/unsorted validators,
  zero validators, duplicate signers, unsorted signers, non-validators, removed
  validators after grace, and grace threshold max(new, previous) are covered by
  the contracts and existing tests.
- Replay and route: EIP-712 domain separation, source/target chain and bridge
  binding, nonce replay protection, and processed-before-transfer ordering are
  present. The reset-remote nonce collision is AUD-03.
- Amounts and over-mint: zero lock, burn, mint and unlock amounts revert;
  `unlock` checks `totalLocked`; fee-on-transfer locks credit the received
  delta; the fuzz invariant checks wrapped supply against locked tokens.
- Addresses and initialization: zero validator, pauser, admin, token,
  recipient, bridge and chain-id checks are present except for the inbound
  sender (AUD-08), token contract check (AUD-10) and repeated `initDecimals`
  (AUD-09). There is no proxy or upgradeable initializer.
- Reentrancy and token calls: fund-moving entry points use `nonReentrant`, and
  `SafeERC20` handles false-return and no-return tokens; `WrappedToken` has no
  transfer hook. No unchecked low-level call exists in the contracts.
- Pause and rescue: pause blocks lock, unlock, mint and burn; pauser cannot
  unpause; rescues are admin-only and cannot touch escrow; rescue events are
  missing (AUD-07).
- Events and storage: `Executed` is emitted with the digest, `CrossTransfer`
  includes the transfer fields and nonce, and validator/limit changes emit
  events. Rescue events and duplicate `initDecimals` events are noted above.
- Deploy guards: validator sorting/threshold/zero checks are enforced by
  constructors; chain-id and window checks are enforced by constructors;
  numeric env casts are not range-checked (AUD-05, AUD-06), and source token
  validation occurs after broadcast (AUD-10).

## Test results

- Existing suite: 41 tests passed.
- New audit repro suite: 10 tests passed.
- Total: 51 tests passed, 0 failed.
- `forge fmt --check` passed.
- `forge build --sizes` passed.
- Pull request CI runs `bridge-tests` (`forge fmt --check`, `forge build --sizes`,
  `forge test -vv`) and `pre-push audit`; results are on the pull request.
