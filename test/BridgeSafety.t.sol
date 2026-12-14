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

contract BridgeSafetyTest is BridgeTestBase {
    function test_setRemoteBridge_rejectsEOA() public {
        vm.chainId(ETH);
        BridgeVault v = new BridgeVault(IERC20(address(token)), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);
        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.RemoteNotContract.selector, alice));
        v.setRemoteBridge(alice);
    }

    function test_resetRemoteBridge_recoversFromTypo() public {
        vm.chainId(ETH);
        BridgeVault v = new BridgeVault(IERC20(address(token)), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);
        vm.prank(admin);
        v.setRemoteBridge(address(ethSet)); // a contract, but the wrong one

        BridgeTypes.Transfer memory back =
            BridgeTypes.Transfer(ARB, address(minter), ETH, address(v), bob, alice, 1 ether, 0);
        bytes[] memory sigs = _sign(v, back, _keys(0, 1));
        vm.expectRevert(BridgeBase.WrongRoute.selector);
        v.unlock(back, sigs);

        vm.prank(admin);
        v.resetRemoteBridge(address(minter));
        assertEq(v.remoteBridge(), address(minter));

        vm.startPrank(alice);
        token.approve(address(v), type(uint256).max);
        assertEq(v.lock(bob, 1 ether, ARB), 1 ether);
        vm.stopPrank();
        v.unlock(back, sigs);
        assertEq(token.balanceOf(alice), 1_000 ether);
    }

    function test_resetRemoteBridge_blockedWhileFundsAtRisk() public {
        _lock(2 ether);
        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.RemoteBridgeNotEmpty.selector, 2 ether));
        vault.resetRemoteBridge(address(0));
    }

    function test_resetRemoteBridge_rejectsNonContract() public {
        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.RemoteNotContract.selector, bob));
        vault.resetRemoteBridge(bob);
    }

    function test_minter_resetRemoteBridge_blockedByWrappedSupply() public {
        uint256 got = _lock(1 ether);
        _mint(_lockMsg(got, 0));
        vm.chainId(ARB);
        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.RemoteBridgeNotEmpty.selector, 1 ether));
        minter.resetRemoteBridge(address(0));
    }

    // ---------------------------------------- validator rotation grace window

    function test_rotation_graceWindowKeepsPendingUnlockAlive() public {
        uint256 got = _lock(5 ether);
        _mint(_lockMsg(got, 0));
        vm.chainId(ARB);
        vm.prank(bob);
        minter.burn(alice, 5 ether, ETH); // wrapped supply back to zero

        // EIP-712 domain includes chain id, so sign on the leg that will verify the message
        vm.chainId(ETH);
        BridgeTypes.Transfer memory back =
            BridgeTypes.Transfer(ARB, address(minter), ETH, address(vault), bob, alice, 5 ether, 0);
        bytes[] memory sigs = _sign(vault, back, _keys(0, 1));

        // the operator rotates the set seconds before the unlock lands
        address[] memory next = new address[](3);
        next[0] = address(0x1000);
        next[1] = address(0x2000);
        next[2] = address(0x3000);
        vm.prank(admin);
        ethSet.setValidators(next, 2);

        vault.unlock(back, sigs); // previous-epoch signatures still valid
        assertEq(token.balanceOf(alice), 1_000 ether);
        assertEq(vault.totalLocked(), 0);
    }

    function test_rotation_graceWindowExpires() public {
        _lock(1 ether);
        BridgeTypes.Transfer memory back =
            BridgeTypes.Transfer(ARB, address(minter), ETH, address(vault), bob, alice, 1 ether, 0);
        bytes[] memory sigs = _sign(vault, back, _keys(0, 1));

        address[] memory next = new address[](3);
        next[0] = address(0x1000);
        next[1] = address(0x2000);
        next[2] = address(0x3000);
        vm.prank(admin);
        ethSet.setValidators(next, 2);

        vm.warp(block.timestamp + ethSet.EPOCH_GRACE_PERIOD() + 1);
        vm.expectRevert(abi.encodeWithSelector(ValidatorSet.SignerNotValidator.selector, vals[0]));
        vault.unlock(back, sigs);
    }

    function test_validatorSet_renounceOwnershipDisabled() public {
        vm.prank(admin);
        vm.expectRevert(ValidatorSet.RenounceDisabled.selector);
        ethSet.renounceOwnership();
    }

    // ------------------------------------------------------------- rescue paths

    function test_vault_rescueSurplus_cannotTouchEscrow() public {
        _lock(1 ether);
        token.mint(address(vault), 5 ether); // arrived with no lock record
        vm.prank(admin);
        vault.rescueSurplus(bob, 5 ether);
        assertEq(token.balanceOf(bob), 5 ether);
        assertEq(vault.totalLocked(), 1 ether);

        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(BridgeVault.InsufficientSurplus.selector, 1 ether, 0));
        vault.rescueSurplus(bob, 1 ether);
    }

    function test_vault_rescueToken_otherTokensOnly() public {
        MockToken other = new MockToken();
        other.mint(address(vault), 3 ether);
        vm.prank(admin);
        vm.expectRevert(BridgeVault.RescueNotAllowed.selector);
        vault.rescueToken(IERC20(address(token)), bob, 1 ether);

        vm.prank(admin);
        vault.rescueToken(IERC20(address(other)), bob, 3 ether);
        assertEq(other.balanceOf(bob), 3 ether);
    }

    // ------------------------------------------------------------ decimals guard

    function test_minter_decimalsMismatch_reverts() public {
        vm.chainId(ARB);
        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(BridgeMinter.DecimalsMismatch.selector, 18, 6));
        minter.initDecimals(6);
    }

    function test_minter_mintBlockedUntilDecimalsValidated() public {
        vm.chainId(ARB);
        BridgeMinter m = new BridgeMinter("W", "W", 18, admin, 1 days, pauser, arbSet, ETH, CAP, WINDOW);
        BridgeTypes.Transfer memory t =
            BridgeTypes.Transfer(ETH, address(vault), ARB, address(m), alice, bob, 1 ether, 0);
        bytes[] memory sigs = _sign(m, t, _keys(0, 1));
        vm.expectRevert(BridgeMinter.DecimalsNotValidated.selector);
        m.mint(t, sigs);
        assertFalse(m.decimalsValidated());
    }

    // --------------------------------------------------------- unlock failures

    function _back(uint256 amount) internal view returns (BridgeTypes.Transfer memory) {
        return BridgeTypes.Transfer(ARB, address(minter), ETH, address(vault), bob, alice, amount, 0);
    }

    function test_unlock_belowThreshold_reverts() public {
        _lock(2 ether);
        BridgeTypes.Transfer memory back = _back(1 ether);
        uint256[] memory one = new uint256[](1);
        one[0] = pks[0];
        bytes[] memory sigs = _sign(vault, back, one);
        vm.expectRevert(abi.encodeWithSelector(ValidatorSet.InsufficientSignatures.selector, 1, 2));
        vault.unlock(back, sigs);
    }

    function test_unlock_duplicateSigner_reverts() public {
        _lock(2 ether);
        BridgeTypes.Transfer memory back = _back(1 ether);
        uint256[] memory dup = new uint256[](2);
        dup[0] = pks[0];
        dup[1] = pks[0];
        bytes[] memory sigs = _sign(vault, back, dup);
        vm.expectRevert(ValidatorSet.SignersNotStrictlyAscending.selector);
        vault.unlock(back, sigs);
    }

    function test_unlock_whenPaused_reverts() public {
        _lock(2 ether);
        vm.prank(pauser);
        vault.pause();
        BridgeTypes.Transfer memory back = _back(1 ether);
        bytes[] memory sigs = _sign(vault, back, _keys(0, 1));
        vm.expectRevert(Pausable.EnforcedPause.selector);
        vault.unlock(back, sigs);
    }

    // ------------------------------------------------------- rate limit changes

    function test_rateLimitIncrease_isDelayed_tighteningIsImmediate() public {
        uint256 cap = vault.rateCapacity();
        vm.prank(admin);
        vault.setRateLimit(cap * 2, WINDOW);
        assertEq(vault.rateCapacity(), cap);

        vm.prank(admin);
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.RateLimitChangeTooEarly.selector, block.timestamp + 1 days));
        vault.activateRateLimit();

        vm.warp(block.timestamp + 1 days);
        vm.prank(admin);
        vault.activateRateLimit();
        assertEq(vault.rateCapacity(), cap * 2);

        vm.prank(admin);
        vault.setRateLimit(cap, WINDOW); // tighten now
        assertEq(vault.rateCapacity(), cap);
    }
}
