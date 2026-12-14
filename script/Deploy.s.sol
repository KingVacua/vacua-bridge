// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Script, console2} from "forge-std/Script.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {IERC20Metadata} from "@openzeppelin/contracts/token/ERC20/extensions/IERC20Metadata.sol";
import {ValidatorSet} from "../src/validators/ValidatorSet.sol";
import {BridgeVault} from "../src/source/BridgeVault.sol";
import {BridgeMinter} from "../src/destination/BridgeMinter.sol";

/// @notice Two-phase deployment. Run `deploySource` on Ethereum and `deployDestination` on
///         Arbitrum, then have the multisig call `setRemoteBridge` on each leg exactly once.
/// @dev All addresses come from environment variables; nothing is hard-coded and no private
///      key is read by this script (pass `--account` / hardware wallet to `forge script`).
///      After a destination deploy the multisig must call `initDecimals(<canonical decimals>)`;
///      the minter refuses to mint until that check passes.
contract Deploy is Script {
    function _validators() internal view returns (address[] memory v, uint256 threshold) {
        v = vm.envAddress("VALIDATORS", ","); // must be strictly ascending
        threshold = vm.envUint("THRESHOLD");
    }

    function deploySource() external returns (ValidatorSet set, BridgeVault vault) {
        (address[] memory v, uint256 t) = _validators();
        address multisig = vm.envAddress("ADMIN_MULTISIG");
        vm.startBroadcast();
        set = new ValidatorSet(multisig, v, t);
        vault = new BridgeVault(
            IERC20(vm.envAddress("CANONICAL_TOKEN")),
            multisig,
            uint48(vm.envUint("ADMIN_DELAY")),
            vm.envAddress("PAUSER"),
            set,
            vm.envUint("REMOTE_CHAIN_ID"),
            vm.envUint("RATE_CAPACITY"),
            vm.envUint("RATE_WINDOW")
        );
        vm.stopBroadcast();
        console2.log("ValidatorSet", address(set));
        console2.log("BridgeVault", address(vault));
        console2.log("canonical decimals", uint256(IERC20Metadata(vm.envAddress("CANONICAL_TOKEN")).decimals()));
    }

    function deployDestination() external returns (ValidatorSet set, BridgeMinter minter) {
        (address[] memory v, uint256 t) = _validators();
        address multisig = vm.envAddress("ADMIN_MULTISIG");
        uint8 decimals_ = uint8(vm.envUint("WRAPPED_DECIMALS"));

        // Optional belt-and-braces check: if the canonical token is reachable from this chain
        // (same chain, or a test fork), compare the real decimals with the configured value.
        address canonical = vm.envOr("CANONICAL_TOKEN", address(0));
        if (canonical != address(0)) {
            uint8 canonicalDecimals = IERC20Metadata(canonical).decimals();
            require(canonicalDecimals == decimals_, "decimals mismatch: WRAPPED_DECIMALS != canonical");
            console2.log("canonical decimals match", uint256(canonicalDecimals));
        }

        vm.startBroadcast();
        set = new ValidatorSet(multisig, v, t);
        minter = new BridgeMinter(
            vm.envString("WRAPPED_NAME"),
            vm.envString("WRAPPED_SYMBOL"),
            decimals_,
            multisig,
            uint48(vm.envUint("ADMIN_DELAY")),
            vm.envAddress("PAUSER"),
            set,
            vm.envUint("REMOTE_CHAIN_ID"),
            vm.envUint("RATE_CAPACITY"),
            vm.envUint("RATE_WINDOW")
        );
        vm.stopBroadcast();
        console2.log("ValidatorSet", address(set));
        console2.log("BridgeMinter", address(minter));
        console2.log("WrappedToken", address(minter.wrapped()));
        console2.log("NEXT: multisig must call initDecimals(", uint256(decimals_));
    }
}
