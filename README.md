# Vacua Bridge — Lock-and-Mint ERC-20 bridge (Ethereum ⇄ Arbitrum One)

Solidity 0.8.28 · OpenZeppelin Contracts v5.7.0 · Foundry

Status: **unaudited reference implementation**. Do not hold real value until an external audit,
a testnet soak, and the deployment checklist below are complete.

## Architecture

```
 Ethereum (chainId 1)                                   Arbitrum One (chainId 42161)
 ┌──────────────────────┐   CrossTransfer event    ┌───────────────────────────┐
 │ BridgeVault          │ ───────────────────────▶ │ BridgeMinter              │
 │  lock()  -> escrow   │   validators wait for    │  mint(Transfer, sigs[])   │
 │  unlock(T, sigs[])   │   finality, sign EIP-712 │  burn()  -> CrossTransfer │
 └─────────┬────────────┘ ◀─────────────────────── └──────────┬────────────────┘
           │ verify()                                          │ verify() / mint()
 ┌─────────▼────────────┐                          ┌──────────▼──────┐ ┌──────────────┐
 │ ValidatorSet (M-of-N)│                          │ ValidatorSet    │ │ WrappedToken │
 └──────────────────────┘                          └─────────────────┘ └──────────────┘
```

| Contract | Single responsibility |
|---|---|
| `libraries/BridgeTypes.sol` | Signed `Transfer` struct, EIP-712 typehash, `CrossTransfer` event |
| `validators/ValidatorSet.sol` | M-of-N signature verification; `Ownable2Step`; atomic set replacement with an on-chain majority floor |
| `common/BridgeBase.sol` | Roles, `Pausable`, `ReentrancyGuard`, route binding, `processedNonces`, outflow rate limit |
| `source/BridgeVault.sol` | Custody of one canonical token: `lock` / `unlock` |
| `destination/BridgeMinter.sol` | Supply control of the wrapped token: `mint` / `burn` |
| `destination/WrappedToken.sol` | ERC-20 whose only minter is the immutable deploying bridge |

### Requirement map

| Requirement | Where |
|---|---|
| `lock()` emits `CrossTransfer(sender, recipient, amount, nonce, targetChainId)` | `BridgeVault.lock` → `BridgeBase._emitOutbound` |
| `mapping(uint256 => bool)` processed nonces | `BridgeBase.processedNonces`, written before any token transfer |
| Two-step ownership / role-based access, multisig-controlled | `AccessControlDefaultAdminRules` (delayed two-step admin) on bridges; `Ownable2Step` on `ValidatorSet` |
| `ReentrancyGuard`, `Pausable` | Every state-changing entry point is `nonReentrant whenNotPaused` |
| Only validator signatures can trigger `mint()` / `unlock()` | `BridgeBase._consumeInbound` → `ValidatorSet.verify` (EIP-712, strictly ascending signers, low-s ECDSA) |
| Safe ERC-20 handling incl. fee-on-transfer | `SafeERC20`; `lock` credits the **balance delta**, never the requested amount |

### Roles

| Role | Holder | Powers | Cannot |
|---|---|---|---|
| `DEFAULT_ADMIN_ROLE` | Admin multisig (e.g. Safe 3-of-5) | Unpause, set rate limit, bind remote (once) | Mint, unlock, change wrapped-token minter |
| `PAUSER_ROLE` | Guardian / monitoring key | Pause | Unpause or move funds |
| `ValidatorSet.owner` | Admin multisig (`Ownable2Step`) | Replace the validator set | Lower threshold below a strict majority |
| Relayer | Anyone | Submit already-signed messages | Forge, alter or replay a message |

## Security assumptions and attack vectors (address before deployment)

1. **Source-chain re-orgs and finality.** Validators must sign only after the `CrossTransfer`
   log is in a **finalized** block. On Ethereum, reverting a finalized block would require
   destroying at least one-third of staked ETH
   ([ethereum.org — Proof-of-stake](https://ethereum.org/en/developers/docs/consensus-mechanisms/pos/)).
   On Arbitrum One, the Sequencer's soft confirmations can be reverted; use the `finalized` tag,
   which follows Ethereum finality (~2 epochs, ~13 min, plus batch posting)
   ([Arbitrum — Finality and chain reorganizations](https://docs.arbitrum.io/how-arbitrum-works/reference/finality-and-reorgs);
   [Arbitrum — Finality](https://docs.arbitrum.io/how-arbitrum-works/deep-dives/finality)).
   Signing at `latest` lets a re-org mint against a lock that no longer exists.
2. **Validator or relayer collusion and key compromise.** The bridge is exactly as safe as M of N
   validator keys. The contract enforces a strict majority on-chain; use ≥ 2/3, independent
   operators, HSM- or MPC-held keys, and separate infrastructure. The token-bucket rate limit
   (`rateCapacity` per `rateWindow`) caps how much a compromised quorum can mint or unlock before
   the guardian pauses. Relayers are untrusted by design: they can delay messages but not forge them.
3. **Fake or spoofed events.** Validators must check the emitting **contract address** and chain,
   not just the event signature, because any contract can emit an identically-shaped
   `CrossTransfer`. On-chain, the signed `Transfer` binds `sourceChainId`, `sourceBridge`,
   `targetChainId` and `targetBridge`, and `_consumeInbound` rejects anything outside the
   configured route (`test_mint_fakeRoute_reverts`).
4. **Signature replay across chains, contracts or forks.** EIP-712 domain separation
   (`name`, `version`, `chainId`, `verifyingContract`) plus the route fields in the struct prevent
   reuse on another chain or deployment ([EIP-712](https://eips.ethereum.org/EIPS/eip-712)).
   `processedNonces` prevents reuse on the same leg. OpenZeppelin `EIP712` recomputes the separator
   if `block.chainid` changes after a fork
   ([OpenZeppelin — Cryptography utils](https://docs.openzeppelin.com/contracts/5.x/api/utils/cryptography)).
5. **Non-standard tokens.** `SafeERC20` supports tokens that return no value and reverts when one
   returns `false` ([OpenZeppelin — ERC-20 utilities](https://docs.openzeppelin.com/contracts/5.x/api/token/erc20)).
   Fee-on-transfer tokens are credited by balance delta, so the destination never mints the fee.
   **Rebasing, ERC-777 hook, pausable/blocklist and upgradeable tokens are out of scope**: a
   negative rebase breaks `totalLocked == balance`, and an issuer freeze can strand escrow.
   Allow-list one vetted token per vault.

Additional operational assumptions:
- **Admin key.** Use a multisig with `adminTransferDelay` ≥ 2 days so an admin hand-over is
  visible before it takes effect ([OpenZeppelin — Access Control](https://docs.openzeppelin.com/contracts/5.x/api/access)).
- **Liveness.** Pausing a leg halts its entry points in both directions. Transfers already locked
  on the other leg stay escrowed and remain executable after unpause, because nonces never expire.
- **Supply invariant.** `wrapped.totalSupply() <= vault.totalLocked() == token.balanceOf(vault)`
  must be monitored off-chain on both chains. Any divergence → pause.
- **Upgradeability.** None, deliberately. A migration requires a new deployment and a drained vault.

## Verification performed

| Check | Result |
|---|---|
| `forge test` | 25 / 25 pass (incl. 512-run fuzz of the supply invariant) |
| Slither (`--exclude-informational`, lib/test filtered) | 6 low/benign findings, reviewed: strict `== 0` guard (intended), timestamp use in rate limit (intended), reentrancy-benign into the bridge's own immutable token while `nonReentrant` is held |

Covered attacks: replay, below-threshold, duplicate signer, non-validator, removed validator,
cross-chain signature reuse, tampered amount, fake source contract, wrong target chain,
reentrancy via token hook, `false`-returning token, no-return token, fee-on-transfer, rate limit,
pause roles, one-time remote binding, two-step ownership.

## Usage

```bash
forge install            # OpenZeppelin v5.7.0 and forge-std are pinned in lib/
forge test -vv
forge script script/Deploy.s.sol --sig "deploySource()" --rpc-url $ETH_RPC --account deployer --broadcast
forge script script/Deploy.s.sol --sig "deployDestination()" --rpc-url $ARB_RPC --account deployer --broadcast
# then, from the admin multisig on each chain: setRemoteBridge(<counterpart>)
```

Required env: `VALIDATORS` (comma-separated, ascending), `THRESHOLD`, `ADMIN_MULTISIG`,
`ADMIN_DELAY`, `PAUSER`, `REMOTE_CHAIN_ID`, `RATE_CAPACITY`, `RATE_WINDOW`, plus
`CANONICAL_TOKEN` (source) or `WRAPPED_NAME` / `WRAPPED_SYMBOL` / `WRAPPED_DECIMALS` (destination).

## Pre-deployment checklist

- [ ] External audit and fix review
- [ ] Testnet soak (Sepolia ⇄ Arbitrum Sepolia) with the production validator software
- [ ] Validators sign only at `finalized`, verify emitter address and chain, and are run by independent operators
- [ ] Threshold ≥ 2/3; keys in HSM/MPC; key-rotation runbook rehearsed via `setValidators`
- [ ] Rate limit sized to an acceptable worst-case loss; guardian paging and auto-pause on invariant break
- [ ] Token vetted against the out-of-scope list in assumption 5

## References

- OpenZeppelin Contracts 5.x — [Access Control (`Ownable2Step`, `AccessControlDefaultAdminRules`)](https://docs.openzeppelin.com/contracts/5.x/api/access),
  [Utils (`Pausable`, `ReentrancyGuard`)](https://docs.openzeppelin.com/contracts/5.x/api/utils),
  [Cryptography (`EIP712`, `ECDSA`)](https://docs.openzeppelin.com/contracts/5.x/api/utils/cryptography),
  [ERC-20 (`SafeERC20`)](https://docs.openzeppelin.com/contracts/5.x/api/token/erc20)
- [EIP-712: Typed structured data hashing and signing](https://eips.ethereum.org/EIPS/eip-712)
- [Ethereum proof-of-stake and finality](https://ethereum.org/en/developers/docs/consensus-mechanisms/pos/)
- [Arbitrum finality](https://docs.arbitrum.io/how-arbitrum-works/deep-dives/finality) and
  [finality and chain reorganizations](https://docs.arbitrum.io/how-arbitrum-works/reference/finality-and-reorgs)
- [Foundry](https://getfoundry.sh/) · [Slither detector documentation](https://github.com/crytic/slither/wiki/Detector-Documentation)
