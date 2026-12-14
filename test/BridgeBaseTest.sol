// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Test, Vm} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {IAccessControl} from "@openzeppelin/contracts/access/IAccessControl.sol";
import {Pausable} from "@openzeppelin/contracts/utils/Pausable.sol";
import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";
import {BridgeTypes, ICrossTransferEvents} from "../src/libraries/BridgeTypes.sol";
import {ValidatorSet} from "../src/validators/ValidatorSet.sol";
import {BridgeBase} from "../src/common/BridgeBase.sol";
import {BridgeVault} from "../src/source/BridgeVault.sol";
import {BridgeMinter} from "../src/destination/BridgeMinter.sol";
import {WrappedToken} from "../src/destination/WrappedToken.sol";
import {
    MockToken,
    FeeOnTransferToken,
    NoReturnToken,
    FalseReturnToken,
    ReentrantToken,
    ILockTarget
} from "./mocks/Tokens.sol";

abstract contract BridgeTestBase is Test, ICrossTransferEvents {
    uint256 constant ETH = 1;
    uint256 constant ARB = 42161;
    uint256 constant CAP = 1_000_000 ether;
    uint256 constant WINDOW = 1 days;

    address admin = makeAddr("multisig");
    address pauser = makeAddr("guardian");
    address alice = makeAddr("alice");
    address bob = makeAddr("bob");

    uint256[] pks; // sorted by derived address
    address[] vals;

    ValidatorSet ethSet;
    ValidatorSet arbSet;
    MockToken token;
    BridgeVault vault;
    BridgeMinter minter;
    WrappedToken wrapped;

    function setUp() public {
        // 3 validators, threshold 2; keep keys sorted by address.
        uint256[3] memory raw = [uint256(0xA11CE), 0xB0B, 0xC0FFEE];
        for (uint256 i; i < 3; ++i) {
            pks.push(raw[i]);
        }
        _sortKeys();
        for (uint256 i; i < 3; ++i) {
            vals.push(vm.addr(pks[i]));
        }

        vm.chainId(ETH);
        ethSet = new ValidatorSet(admin, vals, 2);
        token = new MockToken();
        vault = new BridgeVault(IERC20(address(token)), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);

        vm.chainId(ARB);
        arbSet = new ValidatorSet(admin, vals, 2);
        minter = new BridgeMinter("Wrapped Mock", "wMOCK", 18, admin, 1 days, pauser, arbSet, ETH, CAP, WINDOW);
        wrapped = minter.wrapped();

        vm.prank(admin);
        minter.initDecimals(18); // multisig confirms the canonical token uses 18 decimals

        vm.prank(admin);
        minter.setRemoteBridge(address(vault));
        vm.chainId(ETH);
        vm.prank(admin);
        vault.setRemoteBridge(address(minter));

        token.mint(alice, 1_000 ether);
        vm.prank(alice);
        token.approve(address(vault), type(uint256).max);
    }

    // ------------------------------------------------------------- helpers

    function _sortKeys() internal {
        for (uint256 i; i < pks.length; ++i) {
            for (uint256 j = i + 1; j < pks.length; ++j) {
                if (vm.addr(pks[j]) < vm.addr(pks[i])) (pks[i], pks[j]) = (pks[j], pks[i]);
            }
        }
    }

    function _lockMsg(uint256 amount, uint256 nonce) internal view returns (BridgeTypes.Transfer memory) {
        return BridgeTypes.Transfer(ETH, address(vault), ARB, address(minter), alice, bob, amount, nonce);
    }

    function _sign(BridgeBase leg, BridgeTypes.Transfer memory t, uint256[] memory keys)
        internal
        view
        returns (bytes[] memory sigs)
    {
        bytes32 digest = leg.digestOf(t);
        sigs = new bytes[](keys.length);
        for (uint256 i; i < keys.length; ++i) {
            (uint8 v, bytes32 r, bytes32 s) = vm.sign(keys[i], digest);
            sigs[i] = abi.encodePacked(r, s, v);
        }
    }

    function _keys(uint256 a, uint256 b) internal view returns (uint256[] memory k) {
        k = new uint256[](2);
        k[0] = pks[a];
        k[1] = pks[b];
    }

    function _lock(uint256 amount) internal returns (uint256 received) {
        vm.chainId(ETH);
        vm.prank(alice);
        received = vault.lock(bob, amount, ARB);
    }

    function _mint(BridgeTypes.Transfer memory t) internal {
        vm.chainId(ARB);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1));
        minter.mint(t, sigs);
    }
}
