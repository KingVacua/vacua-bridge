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

contract BridgeTest is BridgeTestBase {
    function test_lock_emitsCrossTransfer_andIncrementsNonce() public {
        vm.chainId(ETH);
        vm.expectEmit(true, true, true, true, address(vault));
        emit CrossTransfer(alice, bob, 10 ether, 0, ARB);
        vm.prank(alice);
        vault.lock(bob, 10 ether, ARB);
        assertEq(vault.nextNonce(), 1);
        assertEq(vault.totalLocked(), 10 ether);
        assertEq(token.balanceOf(address(vault)), 10 ether);
    }

    function test_lock_feeOnTransfer_creditsReceivedAmountOnly() public {
        vm.chainId(ETH);
        FeeOnTransferToken fot = new FeeOnTransferToken();
        BridgeVault v = new BridgeVault(IERC20(address(fot)), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);
        vm.prank(admin);
        v.setRemoteBridge(address(minter));
        fot.mint(alice, 100 ether);
        vm.startPrank(alice);
        fot.approve(address(v), type(uint256).max);
        vm.expectEmit(true, true, true, true, address(v));
        emit CrossTransfer(alice, bob, 99 ether, 0, ARB); // 1% fee never announced
        uint256 received = v.lock(bob, 100 ether, ARB);
        vm.stopPrank();
        assertEq(received, 99 ether);
        assertEq(v.totalLocked(), 99 ether);
    }

    function test_lock_noReturnToken_works() public {
        vm.chainId(ETH);
        NoReturnToken nr = new NoReturnToken();
        BridgeVault v = new BridgeVault(IERC20(address(nr)), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);
        vm.prank(admin);
        v.setRemoteBridge(address(minter));
        nr.mint(alice, 5 ether);
        vm.startPrank(alice);
        nr.approve(address(v), type(uint256).max);
        assertEq(v.lock(bob, 5 ether, ARB), 5 ether);
        vm.stopPrank();
    }

    function test_lock_falseReturnToken_reverts() public {
        vm.chainId(ETH);
        FalseReturnToken ft = new FalseReturnToken();
        BridgeVault v = new BridgeVault(IERC20(address(ft)), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);
        vm.prank(admin);
        v.setRemoteBridge(address(minter));
        ft.mint(alice, 5 ether);
        vm.prank(alice);
        vm.expectRevert(abi.encodeWithSelector(SafeERC20.SafeERC20FailedOperation.selector, address(ft)));
        v.lock(bob, 5 ether, ARB);
    }

    function test_lock_reentrancy_blocked() public {
        vm.chainId(ETH);
        ReentrantToken rt = new ReentrantToken();
        BridgeVault v = new BridgeVault(IERC20(address(rt)), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);
        vm.prank(admin);
        v.setRemoteBridge(address(minter));
        rt.mint(alice, 5 ether);
        rt.arm(ILockTarget(address(v)), ARB);
        vm.prank(alice);
        rt.approve(address(v), type(uint256).max);
        vm.prank(alice);
        vm.expectRevert(ReentrancyGuard.ReentrancyGuardReentrantCall.selector);
        v.lock(bob, 5 ether, ARB);
    }

    function test_lock_wrongTarget_reverts() public {
        vm.chainId(ETH);
        vm.prank(alice);
        vm.expectRevert(BridgeBase.WrongRoute.selector);
        vault.lock(bob, 1 ether, 137);
    }

    function test_lock_zeroRecipient_or_amount_reverts() public {
        vm.chainId(ETH);
        vm.startPrank(alice);
        vm.expectRevert(BridgeBase.ZeroAmount.selector);
        vault.lock(bob, 0, ARB);
        vm.expectRevert(BridgeBase.ZeroAddress.selector);
        vault.lock(address(0), 1 ether, ARB);
        vm.stopPrank();
    }

    // ------------------------------------------------------ circuit breaker

    function test_pause_onlyPauser_unpause_onlyAdmin() public {
        vm.chainId(ETH);
        bytes32 pauserRole = vault.PAUSER_ROLE();
        vm.prank(alice);
        vm.expectRevert(
            abi.encodeWithSelector(IAccessControl.AccessControlUnauthorizedAccount.selector, alice, pauserRole)
        );
        vault.pause();

        vm.prank(pauser);
        vault.pause();
        vm.prank(alice);
        vm.expectRevert(Pausable.EnforcedPause.selector);
        vault.lock(bob, 1 ether, ARB);

        vm.prank(pauser); // guardian cannot unpause
        vm.expectRevert(
            abi.encodeWithSelector(IAccessControl.AccessControlUnauthorizedAccount.selector, pauser, bytes32(0))
        );
        vault.unpause();

        vm.prank(admin);
        vault.unpause();
        _lock(1 ether);
    }

    function test_pausedMinter_rejectsMint() public {
        uint256 got = _lock(10 ether);
        vm.chainId(ARB);
        vm.prank(pauser);
        minter.pause();
        BridgeTypes.Transfer memory t = _lockMsg(got, 0);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1));
        vm.expectRevert(Pausable.EnforcedPause.selector);
        minter.mint(t, sigs);
    }

    // ----------------------------------------------------- mint (destination)

    function test_mint_withThresholdSignatures() public {
        uint256 got = _lock(10 ether);
        _mint(_lockMsg(got, 0));
        assertEq(wrapped.balanceOf(bob), 10 ether);
        assertTrue(minter.processedNonces(0));
    }

    function test_mint_replay_reverts() public {
        uint256 got = _lock(10 ether);
        BridgeTypes.Transfer memory t = _lockMsg(got, 0);
        _mint(t);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1));
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.NonceAlreadyProcessed.selector, 0));
        minter.mint(t, sigs);
    }

    function test_mint_belowThreshold_reverts() public {
        vm.chainId(ARB);
        BridgeTypes.Transfer memory t = _lockMsg(1 ether, 0);
        uint256[] memory one = new uint256[](1);
        one[0] = pks[0];
        bytes[] memory sigs = _sign(minter, t, one);
        vm.expectRevert(abi.encodeWithSelector(ValidatorSet.InsufficientSignatures.selector, 1, 2));
        minter.mint(t, sigs);
    }

    function test_mint_duplicateSigner_reverts() public {
        vm.chainId(ARB);
        BridgeTypes.Transfer memory t = _lockMsg(1 ether, 0);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 0));
        vm.expectRevert(ValidatorSet.SignersNotStrictlyAscending.selector);
        minter.mint(t, sigs);
    }

    function test_mint_nonValidator_reverts() public {
        vm.chainId(ARB);
        BridgeTypes.Transfer memory t = _lockMsg(1 ether, 0);
        uint256 rogue = 0xBAD;
        uint256[] memory k = new uint256[](2);
        // order so the rogue key is checked after a valid one if possible
        (k[0], k[1]) = vm.addr(rogue) > vm.addr(pks[0]) ? (pks[0], rogue) : (rogue, pks[0]);
        bytes[] memory sigs = _sign(minter, t, k);
        vm.expectRevert(abi.encodeWithSelector(ValidatorSet.SignerNotValidator.selector, vm.addr(rogue)));
        minter.mint(t, sigs);
    }

    function test_mint_fakeRoute_reverts() public {
        vm.chainId(ARB);
        // Signed by real validators, but claims a different source contract (fake event origin).
        BridgeTypes.Transfer memory t = _lockMsg(1 ether, 0);
        t.sourceBridge = makeAddr("attacker-contract");
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1));
        vm.expectRevert(BridgeBase.WrongRoute.selector);
        minter.mint(t, sigs);
    }

    function test_mint_signatureForOtherChain_reverts() public {
        // Signatures produced against the ETH-chain domain must not verify on ARB.
        BridgeTypes.Transfer memory t = _lockMsg(1 ether, 0);
        vm.chainId(ETH);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1)); // domain uses chainid 1
        vm.chainId(ARB);
        vm.expectRevert(); // recovers to non-validator addresses
        minter.mint(t, sigs);
    }

    function test_mint_tamperedAmount_reverts() public {
        uint256 got = _lock(10 ether);
        vm.chainId(ARB);
        BridgeTypes.Transfer memory t = _lockMsg(got, 0);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1));
        t.amount = 1_000 ether;
        vm.expectRevert();
        minter.mint(t, sigs);
    }
}
