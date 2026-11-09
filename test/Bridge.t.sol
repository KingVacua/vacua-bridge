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

contract BridgeTest is Test, ICrossTransferEvents {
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

    // ------------------------------------------------------- lock (source)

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
