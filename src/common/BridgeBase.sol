// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {
    AccessControlDefaultAdminRules
} from "@openzeppelin/contracts/access/extensions/AccessControlDefaultAdminRules.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {EIP712} from "@openzeppelin/contracts/utils/cryptography/EIP712.sol";
import {BridgeTypes, ICrossTransferEvents} from "../libraries/BridgeTypes.sol";
import {ValidatorSet} from "../validators/ValidatorSet.sol";

/// @title BridgeBase
/// @notice Shared safety layer for both legs: roles, circuit breaker, reentrancy guard,
///         route binding, replay protection, attestation check and an outflow rate limit.
/// @dev Roles
///      - DEFAULT_ADMIN_ROLE: the multisig. Two-step transfer with a delay
///        (AccessControlDefaultAdminRules). Unpauses, sets limits.
///      - PAUSER_ROLE: a fast-response guardian (can be a smaller multisig or monitor). Can
///        only pause, never unpause, so a compromised guardian can halt but not drain.
///      An admin key can still raise the outflow limit, but only after a delay, and a change
///      must be scheduled on-chain first. A stolen admin key therefore needs two transactions
///      separated by `RATE_LIMIT_CHANGE_DELAY`, which gives the pauser time to react.
abstract contract BridgeBase is
    AccessControlDefaultAdminRules,
    Pausable,
    ReentrancyGuard,
    EIP712,
    ICrossTransferEvents
{
    using BridgeTypes for BridgeTypes.Transfer;

    bytes32 public constant PAUSER_ROLE = keccak256("PAUSER_ROLE");

    /// @notice Delay between scheduling a looser outflow limit and activating it.
    uint256 public constant RATE_LIMIT_CHANGE_DELAY = 1 days;

    error ZeroAddress();
    error ZeroAmount();
    error WrongRoute();
    error NonceAlreadyProcessed(uint256 nonce);
    error RateLimitExceeded(uint256 requested, uint256 available);
    error RemoteAlreadySet();
    error RemoteNotSet();
    error RemoteNotContract(address remote);
    error RemoteBridgeNotEmpty(uint256 atRisk);
    error InvalidRateWindow();
    error NoPendingRateLimit();
    error RateLimitChangeTooEarly(uint256 effectiveAt);

    event Executed(uint256 indexed nonce, address indexed recipient, uint256 amount, bytes32 digest);
    event RateLimitUpdated(uint256 capacity, uint256 window);
    event RateLimitChangeScheduled(uint256 capacity, uint256 window, uint256 effectiveAt);
    event RateLimitChangeCancelled();
    event RemoteBridgeUpdated(address indexed previous, address indexed current);

    /// @notice Attestation authority for inbound messages.
    ValidatorSet public immutable validatorSet;
    /// @notice The only chain this contract sends to and receives from.
    uint256 public immutable remoteChainId;

    /// @notice Counterpart contract on `remoteChainId`. Set once (deploy-order chicken/egg).
    ///         `resetRemoteBridge` allows an admin fix while the bridge holds no funds.
    address public remoteBridge;

    /// @notice Outbound nonce counter for CrossTransfer events emitted by this leg.
    uint256 public nextNonce;

    /// @notice Anti-replay registry for inbound messages. Safe as a single uint256 key because
    ///         the route (remoteChainId, remoteBridge, block.chainid, address(this)) is fixed and
    ///         signed, so every inbound nonce comes from exactly one source counter.
    mapping(uint256 => bool) public processedNonces;

    // Outflow rate limit: at most `rateCapacity` per rolling `rateWindow` (token-bucket refill).
    uint256 public rateCapacity;
    uint256 public rateWindow;
    uint256 private _rateAvailable;
    uint256 private _rateUpdatedAt;

    // Scheduled (looser) limit. Raising the cap is delayed; lowering it is immediate.
    uint256 public pendingRateCapacity;
    uint256 public pendingRateWindow;
    uint256 public pendingRateEffectiveAt;

    constructor(
        string memory name_,
        address admin,
        uint48 adminTransferDelay,
        address pauser,
        ValidatorSet validatorSet_,
        uint256 remoteChainId_,
        uint256 rateCapacity_,
        uint256 rateWindow_
    ) AccessControlDefaultAdminRules(adminTransferDelay, admin) EIP712(name_, "1") {
        if (address(validatorSet_) == address(0) || pauser == address(0)) revert ZeroAddress();
        if (remoteChainId_ == 0 || remoteChainId_ == block.chainid) revert WrongRoute();
        validatorSet = validatorSet_;
        remoteChainId = remoteChainId_;
        _grantRole(PAUSER_ROLE, pauser);
        _setRateLimit(rateCapacity_, rateWindow_);
    }

    // ----------------------------------------------------------------- admin

    /// @notice One-time binding to the counterpart contract. Rejects EOAs, so a typo that
    ///         points at a wallet is caught here instead of freezing every later unlock.
    function setRemoteBridge(address remote) external onlyRole(DEFAULT_ADMIN_ROLE) {
        if (remoteBridge != address(0)) revert RemoteAlreadySet();
        if (remote == address(0)) revert ZeroAddress();
        if (remote.code.length == 0) revert RemoteNotContract(remote);
        remoteBridge = remote;
        emit RemoteBridgeUpdated(address(0), remote);
    }

    /// @notice Recovery path for a wrong binding. Only usable while this leg holds no funds
    ///         (`_fundsAtRisk() == 0`), so it can never move value that users own.
    ///         Pass `address(0)` to clear the binding, then set the correct one.
    // Zero is allowed here on purpose: it clears the binding.
    // forge-lint: disable-next-line(missing-zero-check)
    function resetRemoteBridge(address remote) external onlyRole(DEFAULT_ADMIN_ROLE) {
        if (remoteBridge == address(0)) revert RemoteNotSet();
        uint256 atRisk = _fundsAtRisk();
        if (atRisk != 0) revert RemoteBridgeNotEmpty(atRisk);
        if (remote != address(0) && remote.code.length == 0) revert RemoteNotContract(remote);
        address previous = remoteBridge;
        remoteBridge = remote;
        emit RemoteBridgeUpdated(previous, remote);
    }

    function pause() external onlyRole(PAUSER_ROLE) {
        _pause();
    }

    function unpause() external onlyRole(DEFAULT_ADMIN_ROLE) {
        _unpause();
    }

    /// @notice Tighten the limit now, or schedule a looser one for activation later.
    function setRateLimit(uint256 capacity, uint256 window) external onlyRole(DEFAULT_ADMIN_ROLE) {
        if (window == 0) revert InvalidRateWindow();
        if (capacity <= rateCapacity) {
            _setRateLimit(capacity, window);
            return;
        }
        pendingRateCapacity = capacity;
        pendingRateWindow = window;
        pendingRateEffectiveAt = block.timestamp + RATE_LIMIT_CHANGE_DELAY;
        emit RateLimitChangeScheduled(capacity, window, pendingRateEffectiveAt);
    }

    /// @notice Activate a scheduled looser limit after its delay has passed.
    function activateRateLimit() external onlyRole(DEFAULT_ADMIN_ROLE) {
        uint256 effectiveAt = pendingRateEffectiveAt;
        if (effectiveAt == 0) revert NoPendingRateLimit();
        if (block.timestamp < effectiveAt) revert RateLimitChangeTooEarly(effectiveAt);
        uint256 capacity = pendingRateCapacity;
        uint256 window = pendingRateWindow;
        pendingRateCapacity = 0;
        pendingRateWindow = 0;
        pendingRateEffectiveAt = 0;
        _setRateLimit(capacity, window);
    }

    function cancelRateLimitChange() external onlyRole(DEFAULT_ADMIN_ROLE) {
        pendingRateCapacity = 0;
        pendingRateWindow = 0;
        pendingRateEffectiveAt = 0;
        emit RateLimitChangeCancelled();
    }

    function rateAvailable() public view returns (uint256) {
        uint256 elapsed = block.timestamp - _rateUpdatedAt;
        uint256 refill = (rateCapacity * elapsed) / rateWindow;
        uint256 next = _rateAvailable + refill;
        return next > rateCapacity ? rateCapacity : next;
    }

    /// @notice EIP-712 digest validators must sign for `t` on this leg.
    function digestOf(BridgeTypes.Transfer calldata t) public view returns (bytes32) {
        return _hashTypedDataV4(t.hash());
    }

    // -------------------------------------------------------------- internal

    /// @notice Value this leg holds for users. A non-zero result blocks `resetRemoteBridge`.
    /// @dev Both legs override this: the vault returns `totalLocked`, the minter the wrapped supply.
    function _fundsAtRisk() internal view virtual returns (uint256) {
        return 0;
    }

    /// @dev Outbound: assign a nonce and emit the event validators observe.
    function _emitOutbound(address recipient, uint256 amount, uint256 targetChainId) internal {
        if (recipient == address(0)) revert ZeroAddress();
        if (targetChainId != remoteChainId || remoteBridge == address(0)) revert WrongRoute();
        uint256 nonce = nextNonce++;
        emit CrossTransfer(msg.sender, recipient, amount, nonce, targetChainId);
    }

    /// @dev Inbound: route check -> replay check -> signatures -> mark processed -> rate limit.
    ///      State is written before the caller performs any token transfer (checks-effects-interactions).
    function _consumeInbound(BridgeTypes.Transfer calldata t, bytes[] calldata signatures) internal {
        if (
            t.sourceChainId != remoteChainId || t.sourceBridge != remoteBridge || remoteBridge == address(0)
                || t.targetChainId != block.chainid || t.targetBridge != address(this)
        ) revert WrongRoute();
        if (t.recipient == address(0)) revert ZeroAddress();
        if (t.amount == 0) revert ZeroAmount();
        if (processedNonces[t.nonce]) revert NonceAlreadyProcessed(t.nonce);

        bytes32 digest = digestOf(t);
        validatorSet.verify(digest, signatures);

        processedNonces[t.nonce] = true;
        _consumeRate(t.amount);
        emit Executed(t.nonce, t.recipient, t.amount, digest);
    }

    function _consumeRate(uint256 amount) private {
        uint256 available = rateAvailable();
        if (amount > available) revert RateLimitExceeded(amount, available);
        _rateAvailable = available - amount;
        _rateUpdatedAt = block.timestamp;
    }

    /// @dev Keeps the current bucket level instead of refilling to full, so a limit change
    ///      cannot be used to gain instant outflow headroom.
    function _setRateLimit(uint256 capacity, uint256 window) private {
        if (window == 0) revert InvalidRateWindow();
        uint256 available = _rateUpdatedAt == 0 ? capacity : rateAvailable();
        rateCapacity = capacity;
        rateWindow = window;
        _rateAvailable = available > capacity ? capacity : available;
        _rateUpdatedAt = block.timestamp;
        emit RateLimitUpdated(capacity, window);
    }
}
