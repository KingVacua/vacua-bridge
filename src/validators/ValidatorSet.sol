// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";

/// @title ValidatorSet
/// @notice Single responsibility: decide whether a digest carries a valid M-of-N attestation.
/// @dev Owned by a multisig through Ownable2Step (the new owner must accept, which prevents
///      handing control to a mistyped address). The set is replaced atomically so the
///      majority invariant can never be broken half-way through an update.
contract ValidatorSet is Ownable2Step {
    error EmptySet();
    error ZeroValidator();
    error DuplicateOrUnsorted();
    error ThresholdBelowMajority(uint256 threshold, uint256 count);
    error ThresholdAboveCount(uint256 threshold, uint256 count);
    error InsufficientSignatures(uint256 provided, uint256 threshold);
    error SignerNotValidator(address signer);
    error SignersNotStrictlyAscending();

    event ValidatorSetUpdated(uint256 indexed epoch, address[] validators, uint256 threshold);

    /// @notice Incremented on every update so operators can tell which set signed what.
    uint256 public epoch;
    uint256 public threshold;
    address[] private _validators;
    mapping(address => uint256) private _epochOf; // validator => epoch it belongs to (0 = none)

    constructor(address initialOwner, address[] memory validators_, uint256 threshold_) Ownable(initialOwner) {
        _setValidators(validators_, threshold_);
    }

    /// @notice Replace the whole validator set. `validators_` must be strictly ascending.
    function setValidators(address[] calldata validators_, uint256 threshold_) external onlyOwner {
        _setValidators(validators_, threshold_);
    }

    function validators() external view returns (address[] memory) {
        return _validators;
    }

    function isValidator(address account) public view returns (bool) {
        return account != address(0) && _epochOf[account] == epoch;
    }

    /// @notice Reverts unless `signatures` contains >= threshold valid, distinct validator signatures.
    /// @dev Signers must be strictly ascending by address: this rejects duplicates in O(n)
    ///      without extra storage. ECDSA.recover rejects malleable (high-s) signatures.
    function verify(bytes32 digest, bytes[] calldata signatures) external view {
        uint256 required = threshold;
        if (signatures.length < required) revert InsufficientSignatures(signatures.length, required);
        address last = address(0);
        for (uint256 i; i < signatures.length; ++i) {
            address signer = ECDSA.recover(digest, signatures[i]);
            if (signer <= last) revert SignersNotStrictlyAscending();
            if (!isValidator(signer)) revert SignerNotValidator(signer);
            last = signer;
        }
    }

    function _setValidators(address[] memory validators_, uint256 threshold_) private {
        uint256 count = validators_.length;
        if (count == 0) revert EmptySet();
        if (threshold_ > count) revert ThresholdAboveCount(threshold_, count);
        // Strict majority floor on-chain; production deployments should use >= 2/3.
        if (threshold_ * 2 <= count) revert ThresholdBelowMajority(threshold_, count);

        uint256 newEpoch = epoch + 1;
        address last = address(0);
        for (uint256 i; i < count; ++i) {
            address v = validators_[i];
            if (v == address(0)) revert ZeroValidator();
            if (v <= last) revert DuplicateOrUnsorted();
            _epochOf[v] = newEpoch;
            last = v;
        }
        epoch = newEpoch; // previous members are invalidated implicitly
        threshold = threshold_;
        _validators = validators_;
        emit ValidatorSetUpdated(newEpoch, validators_, threshold_);
    }
}
