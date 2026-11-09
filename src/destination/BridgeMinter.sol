// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {BridgeBase} from "../common/BridgeBase.sol";
import {BridgeTypes} from "../libraries/BridgeTypes.sol";
import {ValidatorSet} from "../validators/ValidatorSet.sol";
import {WrappedToken} from "./WrappedToken.sol";

/// @title BridgeMinter (destination leg, e.g. Arbitrum One)
/// @notice Single responsibility: supply control of the wrapped representation.
///         `mint` executes validator-attested locks; `burn` destroys wrapped tokens and emits
///         CrossTransfer so validators can authorise an `unlock` on the source vault.
contract BridgeMinter is BridgeBase {
    /// @notice Deployed by this contract, so this contract is its sole, immutable minter.
    WrappedToken public immutable wrapped;

    constructor(
        string memory tokenName,
        string memory tokenSymbol,
        uint8 tokenDecimals,
        address admin,
        uint48 adminTransferDelay,
        address pauser,
        ValidatorSet validatorSet_,
        uint256 remoteChainId_,
        uint256 rateCapacity_,
        uint256 rateWindow_
    )
        BridgeBase(
            "VacuaBridgeMinter",
            admin,
            adminTransferDelay,
            pauser,
            validatorSet_,
            remoteChainId_,
            rateCapacity_,
            rateWindow_
        )
    {
        wrapped = new WrappedToken(tokenName, tokenSymbol, tokenDecimals);
    }

    /// @notice Mint for a validator-attested lock on the source vault.
    /// @dev Permissionless relaying; authority comes solely from the M-of-N signatures.
    function mint(BridgeTypes.Transfer calldata t, bytes[] calldata signatures) external nonReentrant whenNotPaused {
        _consumeInbound(t, signatures);
        wrapped.mint(t.recipient, t.amount);
    }

    /// @notice Burn caller's wrapped tokens and request an unlock on `targetChainId`.
    function burn(address recipient, uint256 amount, uint256 targetChainId) external nonReentrant whenNotPaused {
        if (amount == 0) revert ZeroAmount();
        wrapped.burn(msg.sender, amount);
        _emitOutbound(recipient, amount, targetChainId);
    }
}
