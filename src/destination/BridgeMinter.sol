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
    error DecimalsNotValidated();
    error DecimalsMismatch(uint8 wrapped, uint8 canonical);

    event DecimalsValidated(uint8 decimals);

    /// @notice Deployed by this contract, so this contract is its sole, immutable minter.
    WrappedToken public immutable wrapped;

    /// @notice True once an operator has confirmed the wrapped decimals against the canonical token.
    ///         Minting is blocked until then, so a 6-decimal token can never be wrapped as an
    ///         18-decimal one and mint 1e12 units per unit.
    bool public decimalsValidated;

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

    /// @notice Confirm the decimals of the canonical token on the source chain.
    /// @dev The multisig reads `IERC20Metadata(canonical).decimals()` off-chain (or through
    ///      `script/Deploy.s.sol` when `CANONICAL_TOKEN` is set) and passes it here. A mismatch
    ///      reverts, so no wrapped supply can exist at the wrong scale.
    function initDecimals(uint8 canonicalDecimals) external onlyRole(DEFAULT_ADMIN_ROLE) {
        uint8 mine = wrapped.decimals();
        if (canonicalDecimals != mine) revert DecimalsMismatch(mine, canonicalDecimals);
        decimalsValidated = true;
        emit DecimalsValidated(canonicalDecimals);
    }

    /// @notice Mint for a validator-attested lock on the source vault.
    /// @dev Permissionless relaying; authority comes solely from the M-of-N signatures.
    function mint(BridgeTypes.Transfer calldata t, bytes[] calldata signatures) external nonReentrant whenNotPaused {
        if (!decimalsValidated) revert DecimalsNotValidated();
        _consumeInbound(t, signatures);
        wrapped.mint(t.recipient, t.amount);
    }

    /// @notice Burn caller's wrapped tokens and request an unlock on `targetChainId`.
    function burn(address recipient, uint256 amount, uint256 targetChainId) external nonReentrant whenNotPaused {
        if (amount == 0) revert ZeroAmount();
        wrapped.burn(msg.sender, amount);
        _emitOutbound(recipient, amount, targetChainId);
    }

    /// @dev Outstanding wrapped supply is a claim on the vault, so the remote binding cannot be
    ///      reset while any exists.
    function _fundsAtRisk() internal view override returns (uint256) {
        return wrapped.totalSupply();
    }
}
