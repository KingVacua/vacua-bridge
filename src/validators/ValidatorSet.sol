// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {ECDSA} from "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";

/// @title ValidatorSet
/// @notice Single responsibility: decide whether a digest carries a valid M-of-N attestation.
/// @dev Owned by a multisig through Ownable2Step (the new owner must accept, which prevents
///      handing control to a mistyped address). The set is replaced atomically so the
///      majority invariant can never be broken half-way through an update.
///      A rotation no longer kills signatures that were made moments before it: members of
///      the previous set stay valid for `EPOCH_GRACE_PERIOD`, and a message that uses any
///      previous member must carry `max(newThreshold, previousThreshold)` signatures.
contract ValidatorSet is Ownable2Step {
    error EmptySet();
    error ZeroValidator();
    error DuplicateOrUnsorted();
    error ThresholdBelowMajority(uint256 threshold, uint256 count);
    error ThresholdAboveCount(uint256 threshold, uint256 count);
    error InsufficientSignatures(uint256 provided, uint256 threshold);
    error SignerNotValidator(address signer);
    error SignersNotStrictlyAscending();
    error RenounceDisabled();

    event ValidatorSetUpdated(uint256 indexed epoch, address[] validators, uint256 threshold);
    event GraceWindowOpened(uint256 indexed epoch, uint256 until);

    /// @notice How long the previous set keeps signing power after a rotation.
    uint64 public constant EPOCH_GRACE_PERIOD = 24 hours;

    /// @notice Incremented on every update so operators can tell which set signed what.
    uint256 public epoch;
    uint256 public threshold;
    /// @notice Threshold of the set that was replaced, used while the grace window is open.
    uint256 public previousThreshold;
    /// @notice Timestamp until which the previous set is still accepted (0 = closed).
    uint64 public previousEpochValidUntil;

    address[] private _validators;
    mapping(address => uint256) private _epochOf; // validator => epoch it belongs to (0 = none)
    mapping(address => uint256) private _previousEpochOf; // validator => last epoch it left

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

    /// @notice True while `account` signed under the set that the last rotation replaced.
    function isGraceValidator(address account) public view returns (bool) {
        return block.timestamp <= previousEpochValidUntil && epoch > 1 && _previousEpochOf[account] == epoch - 1;
    }

    /// @notice Reverts unless `signatures` contains >= threshold valid, distinct validator signatures.
    /// @dev Signers must be strictly ascending by address: this rejects duplicates in O(n)
    ///      without extra storage. ECDSA.recover rejects malleable (high-s) signatures.
    ///      If any signer is only valid through the grace window, the stricter of the two
    ///      thresholds applies, so a rotation that lowers the threshold cannot be abused.
    function verify(bytes32 digest, bytes[] calldata signatures) external view {
        uint256 required = threshold;
        if (signatures.length < required) revert InsufficientSignatures(signatures.length, required);

        address last = address(0);
        bool usedGrace = false;
        for (uint256 i; i < signatures.length; ++i) {
            address signer = ECDSA.recover(digest, signatures[i]);
            if (signer <= last) revert SignersNotStrictlyAscending();
            if (isValidator(signer)) {
                // member of the current set
            } else if (isGraceValidator(signer)) {
                usedGrace = true;
            } else {
                revert SignerNotValidator(signer);
            }
            last = signer;
        }

        if (usedGrace) {
            uint256 strict = previousThreshold > required ? previousThreshold : required;
            if (signatures.length < strict) revert InsufficientSignatures(signatures.length, strict);
        }
    }

    /// @dev Renouncing ownership would freeze `setValidators` forever, so rotation would be
    ///      impossible after an incident. Use `transferOwnership` + `acceptOwnership` instead.
    function renounceOwnership() public pure override {
        revert RenounceDisabled();
    }

    function _setValidators(address[] memory validators_, uint256 threshold_) private {
        uint256 count = validators_.length;
        if (count == 0) revert EmptySet();
        if (threshold_ > count) revert ThresholdAboveCount(threshold_, count);
        // Strict majority floor on-chain; production deployments should use >= 2/3.
        if (threshold_ * 2 <= count) revert ThresholdBelowMajority(threshold_, count);

        uint256 prevEpoch = epoch;
        if (prevEpoch != 0) {
            // Remember who was a member of the set that is about to be replaced.
            for (uint256 i; i < _validators.length; ++i) {
                _previousEpochOf[_validators[i]] = prevEpoch;
            }
            previousThreshold = threshold;
            // forge-lint: disable-next-line(unsafe-typecast)
            previousEpochValidUntil = uint64(block.timestamp) + EPOCH_GRACE_PERIOD;
            emit GraceWindowOpened(prevEpoch + 1, previousEpochValidUntil);
        }

        uint256 newEpoch = prevEpoch + 1;
        address last = address(0);
        for (uint256 i; i < count; ++i) {
            address v = validators_[i];
            if (v == address(0)) revert ZeroValidator();
            if (v <= last) revert DuplicateOrUnsorted();
            _epochOf[v] = newEpoch;
            last = v;
        }
        epoch = newEpoch; // previous members are invalidated after the grace window
        threshold = threshold_;
        _validators = validators_;
        emit ValidatorSetUpdated(newEpoch, validators_, threshold_);
    }
}
