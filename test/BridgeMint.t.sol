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

import {BridgeTestBase} from "./BridgeBaseTest.sol";

contract BridgeMintTest is BridgeTestBase {
    function test_mint_rateLimit_enforced_andRefills() public {
        vm.chainId(ARB);
        vm.prank(admin);
        minter.setRateLimit(5 ether, WINDOW);
        BridgeTypes.Transfer memory t = _lockMsg(6 ether, 0);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1));
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.RateLimitExceeded.selector, 6 ether, 5 ether));
        minter.mint(t, sigs);

        _mint(_lockMsg(5 ether, 1));
        assertEq(minter.rateAvailable(), 0);
        vm.warp(block.timestamp + WINDOW / 2);
        assertEq(minter.rateAvailable(), 2.5 ether);
    }

    function test_wrappedToken_onlyBridgeCanMint() public {
        vm.expectRevert(WrappedToken.OnlyBridge.selector);
        wrapped.mint(alice, 1);
    }

    // ------------------------------------------------- burn -> unlock round trip

    function test_roundTrip_burnThenUnlock() public {
        uint256 got = _lock(10 ether);
        _mint(_lockMsg(got, 0));

        vm.chainId(ARB);
        vm.expectEmit(true, true, true, true, address(minter));
        emit CrossTransfer(bob, alice, 4 ether, 0, ETH);
        vm.prank(bob);
        minter.burn(alice, 4 ether, ETH);
        assertEq(wrapped.balanceOf(bob), 6 ether);

        BridgeTypes.Transfer memory back =
            BridgeTypes.Transfer(ARB, address(minter), ETH, address(vault), bob, alice, 4 ether, 0);
        vm.chainId(ETH);
        bytes[] memory sigs = _sign(vault, back, _keys(1, 2));
        uint256 before = token.balanceOf(alice);
        vault.unlock(back, sigs);
        assertEq(token.balanceOf(alice) - before, 4 ether);
        assertEq(vault.totalLocked(), 6 ether);

        vm.expectRevert(abi.encodeWithSelector(BridgeBase.NonceAlreadyProcessed.selector, 0));
        vault.unlock(back, sigs);
    }

    function test_unlock_cannotExceedLocked() public {
        _lock(1 ether);
        BridgeTypes.Transfer memory back =
            BridgeTypes.Transfer(ARB, address(minter), ETH, address(vault), bob, alice, 2 ether, 0);
        vm.chainId(ETH);
        bytes[] memory sigs = _sign(vault, back, _keys(0, 1));
        vm.expectRevert(abi.encodeWithSelector(BridgeVault.InsufficientLocked.selector, 2 ether, 1 ether));
        vault.unlock(back, sigs);
    }

    // ------------------------------------------------------------ admin safety

    function test_remoteBridge_isOneTime() public {
        vm.chainId(ETH);
        vm.prank(admin);
        vm.expectRevert(BridgeBase.RemoteAlreadySet.selector);
        vault.setRemoteBridge(makeAddr("other"));
    }

    function test_validatorSet_requiresMajority_andTwoStepOwnership() public {
        address[] memory v = new address[](4);
        for (uint256 i; i < 3; ++i) {
            v[i] = vals[i];
        }
        v[3] = address(type(uint160).max);
        vm.startPrank(admin);
        vm.expectRevert(abi.encodeWithSelector(ValidatorSet.ThresholdBelowMajority.selector, 2, 4));
        ethSet.setValidators(v, 2);
        ethSet.setValidators(v, 3);
        assertEq(ethSet.epoch(), 2);

        address next = makeAddr("new-multisig");
        ethSet.transferOwnership(next);
        vm.stopPrank();
        assertEq(ethSet.owner(), admin); // not transferred until accepted
        vm.prank(next);
        ethSet.acceptOwnership();
        assertEq(ethSet.owner(), next);
    }

    function test_removedValidator_signaturesInvalid() public {
        address[] memory v = new address[](1);
        v[0] = vals[0];
        vm.chainId(ARB);
        vm.prank(admin);
        arbSet.setValidators(v, 1);
        vm.warp(block.timestamp + arbSet.EPOCH_GRACE_PERIOD() + 1); // grace window over
        BridgeTypes.Transfer memory t = _lockMsg(1 ether, 0);
        uint256[] memory k = new uint256[](1);
        k[0] = pks[1];
        bytes[] memory sigs = _sign(minter, t, k);
        vm.expectRevert(abi.encodeWithSelector(ValidatorSet.SignerNotValidator.selector, vals[1]));
        minter.mint(t, sigs);
    }

    // ------------------------------------------------------------- invariants (fuzz)

    function testFuzz_wrappedSupplyNeverExceedsLocked(uint96 a, uint96 b) public {
        uint256 x = bound(uint256(a), 1, 400 ether);
        uint256 y = bound(uint256(b), 1, 400 ether);
        uint256 g1 = _lock(x);
        uint256 g2 = _lock(y);
        _mint(_lockMsg(g1, 0));
        _mint(_lockMsg(g2, 1));
        assertLe(wrapped.totalSupply(), vault.totalLocked());
        assertEq(vault.totalLocked(), token.balanceOf(address(vault)));
    }
}
