// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {BridgeBase} from "../common/BridgeBase.sol";
import {BridgeTypes} from "../libraries/BridgeTypes.sol";
import {ValidatorSet} from "../validators/ValidatorSet.sol";

/// @title BridgeVault (source leg, e.g. Ethereum)
/// @notice Single responsibility: custody of one canonical ERC-20.
///         `lock` escrows tokens and emits CrossTransfer; `unlock` releases them when
///         validators attest to a burn on the destination leg.
contract BridgeVault is BridgeBase {
    using SafeERC20 for IERC20;

    error InsufficientLocked(uint256 requested, uint256 locked);

    /// @notice The only token this vault accepts. One vault per token keeps accounting isolated.
    IERC20 public immutable token;

    /// @notice Tokens held on behalf of the destination supply. Must always be >= wrapped supply.
    uint256 public totalLocked;

    constructor(
        IERC20 token_,
        address admin,
        uint48 adminTransferDelay,
        address pauser,
        ValidatorSet validatorSet_,
        uint256 remoteChainId_,
        uint256 rateCapacity_,
        uint256 rateWindow_
    )
        BridgeBase(
            "VacuaBridgeVault",
            admin,
            adminTransferDelay,
            pauser,
            validatorSet_,
            remoteChainId_,
            rateCapacity_,
            rateWindow_
        )
    {
        if (address(token_) == address(0)) revert ZeroAddress();
        token = token_;
    }

    /// @notice Escrow `amount` and request a mint of the *received* amount on `targetChainId`.
    /// @dev Fee-on-transfer safe: credit = balance delta, not the requested amount. SafeERC20
    ///      handles tokens that return no bool (e.g. USDT) and reverts on `false`.
    /// @return received Amount actually escrowed and announced in CrossTransfer.
    function lock(address recipient, uint256 amount, uint256 targetChainId)
        external
        nonReentrant
        whenNotPaused
        returns (uint256 received)
    {
        if (amount == 0) revert ZeroAmount();
        uint256 before = token.balanceOf(address(this));
        token.safeTransferFrom(msg.sender, address(this), amount);
        received = token.balanceOf(address(this)) - before;
        if (received == 0) revert ZeroAmount();

        totalLocked += received;
        _emitOutbound(recipient, received, targetChainId);
    }

    /// @notice Release escrow for a validator-attested burn on the destination leg.
    /// @dev Callable by anyone (permissionless relaying); authority comes from the signatures.
    function unlock(BridgeTypes.Transfer calldata t, bytes[] calldata signatures) external nonReentrant whenNotPaused {
        _consumeInbound(t, signatures); // marks nonce processed before any external call
        if (t.amount > totalLocked) revert InsufficientLocked(t.amount, totalLocked);
        totalLocked -= t.amount;
        token.safeTransfer(t.recipient, t.amount);
    }
}
