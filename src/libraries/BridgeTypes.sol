// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// @title BridgeTypes
/// @notice Shared message format and event for both bridge legs.
/// @dev Every field that identifies *where* a message came from and *where* it may be
///      executed is part of the signed payload. Validators therefore attest to a single,
///      fully-bound route (source chain + source contract -> target chain + target contract),
///      which is what makes a plain `mapping(uint256 => bool)` nonce registry safe on each leg.
library BridgeTypes {
    /// @notice A cross-chain transfer as observed on the source leg and attested by validators.
    struct Transfer {
        uint256 sourceChainId; // chain where tokens were locked / burned
        address sourceBridge; // contract that emitted CrossTransfer
        uint256 targetChainId; // chain where tokens are minted / unlocked
        address targetBridge; // contract allowed to execute the message
        address sender; // account that locked / burned on the source leg
        address recipient; // account that receives on the target leg
        uint256 amount; // amount actually received by the source leg (post-fee)
        uint256 nonce; // strictly increasing per source bridge
    }

    /// @dev EIP-712 type string. Field order must match `Transfer` exactly.
    bytes32 internal constant TRANSFER_TYPEHASH = keccak256(
        "Transfer(uint256 sourceChainId,address sourceBridge,uint256 targetChainId,address targetBridge,address sender,address recipient,uint256 amount,uint256 nonce)"
    );

    function hash(Transfer calldata t) internal pure returns (bytes32) {
        return keccak256(
            abi.encode(
                TRANSFER_TYPEHASH,
                t.sourceChainId,
                t.sourceBridge,
                t.targetChainId,
                t.targetBridge,
                t.sender,
                t.recipient,
                t.amount,
                t.nonce
            )
        );
    }
}

/// @notice Emitted by the source leg of either direction. Off-chain validators watch this event.
interface ICrossTransferEvents {
    event CrossTransfer(
        address indexed sender, address indexed recipient, uint256 amount, uint256 indexed nonce, uint256 targetChainId
    );
}
