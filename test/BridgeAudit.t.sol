// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Vm} from "forge-std/Vm.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {BridgeBase} from "../src/common/BridgeBase.sol";
import {BridgeTypes} from "../src/libraries/BridgeTypes.sol";
import {BridgeVault} from "../src/source/BridgeVault.sol";
import {BridgeMinter} from "../src/destination/BridgeMinter.sol";
import {WrappedToken} from "../src/destination/WrappedToken.sol";
import {ValidatorSet} from "../src/validators/ValidatorSet.sol";
import {MockToken} from "./mocks/Tokens.sol";
import {BridgeTestBase} from "./BridgeBaseTest.sol";
import {Deploy} from "../script/Deploy.s.sol";

/// @notice Read-only adversarial tests. Each test proves current behavior without changing contracts.
contract BridgeAuditTest is BridgeTestBase {
    function _setDeployEnv(uint256 adminDelay, uint256 wrappedDecimals, address canonical) internal {
        string memory validatorList =
            string.concat(vm.toString(vals[0]), ",", vm.toString(vals[1]), ",", vm.toString(vals[2]));
        vm.setEnv("VALIDATORS", validatorList);
        vm.setEnv("THRESHOLD", "2");
        vm.setEnv("ADMIN_MULTISIG", vm.toString(admin));
        vm.setEnv("ADMIN_DELAY", vm.toString(adminDelay));
        vm.setEnv("PAUSER", vm.toString(pauser));
        vm.setEnv("REMOTE_CHAIN_ID", vm.toString(ETH));
        vm.setEnv("RATE_CAPACITY", vm.toString(CAP));
        vm.setEnv("RATE_WINDOW", vm.toString(WINDOW));
        vm.setEnv("WRAPPED_NAME", "Wrapped Audit");
        vm.setEnv("WRAPPED_SYMBOL", "wAUD");
        vm.setEnv("WRAPPED_DECIMALS", vm.toString(wrappedDecimals));
        vm.setEnv("CANONICAL_TOKEN", vm.toString(canonical));
    }

    /// @notice A same-capacity, shorter-window change is looser but activates immediately.
    function test_audit_rateLimitWindowChangeBypassesDelay() public {
        vm.chainId(ARB);
        vm.prank(admin);
        minter.setRateLimit(10 ether, WINDOW);

        BridgeTypes.Transfer memory t0 = _lockMsg(10 ether, 0);
        bytes[] memory sigs0 = _sign(minter, t0, _keys(0, 1));
        minter.mint(t0, sigs0);
        assertEq(minter.rateAvailable(), 0);

        vm.prank(admin);
        minter.setRateLimit(10 ether, 1);

        assertEq(minter.rateCapacity(), 10 ether);
        assertEq(minter.rateWindow(), 1);
        assertEq(minter.pendingRateEffectiveAt(), 0);

        vm.warp(block.timestamp + 1);
        assertEq(minter.rateAvailable(), 10 ether);

        BridgeTypes.Transfer memory t1 = _lockMsg(10 ether, 1);
        bytes[] memory sigs1 = _sign(minter, t1, _keys(0, 1));
        minter.mint(t1, sigs1);
        assertEq(wrapped.balanceOf(bob), 20 ether);
    }

    /// @notice A large capacity causes checked overflow in `rateAvailable`, blocking repair too.
    function test_audit_rateLimitOverflowBricksInboundRepair() public {
        vm.chainId(ARB);
        uint256 huge = type(uint256).max / 2 + 1;

        vm.prank(admin);
        minter.setRateLimit(huge, 1);
        vm.warp(block.timestamp + minter.RATE_LIMIT_CHANGE_DELAY());
        vm.prank(admin);
        minter.activateRateLimit();
        assertEq(minter.rateCapacity(), huge);

        vm.warp(block.timestamp + 2);
        vm.expectRevert();
        minter.rateAvailable();

        vm.prank(admin);
        vm.expectRevert();
        minter.setRateLimit(1 ether, WINDOW);
    }

    /// @notice Resetting the remote keeps processed nonces, blocking a replacement remote's nonce 0.
    function test_audit_resetRemoteCollidesWithProcessedNonce() public {
        _lock(1 ether);

        BridgeTypes.Transfer memory first =
            BridgeTypes.Transfer(ARB, address(minter), ETH, address(vault), bob, alice, 1 ether, 0);
        bytes[] memory firstSigs = _sign(vault, first, _keys(0, 1));
        vault.unlock(first, firstSigs);

        assertEq(vault.totalLocked(), 0);
        assertTrue(vault.processedNonces(0));

        address replacement = address(new MockToken());
        vm.prank(admin);
        vault.resetRemoteBridge(replacement);
        assertEq(vault.remoteBridge(), replacement);

        _lock(1 ether);
        BridgeTypes.Transfer memory next =
            BridgeTypes.Transfer(ARB, replacement, ETH, address(vault), bob, alice, 1 ether, 0);
        bytes[] memory nextSigs = _sign(vault, next, _keys(0, 1));
        vm.expectRevert(abi.encodeWithSelector(BridgeBase.NonceAlreadyProcessed.selector, 0));
        vault.unlock(next, nextSigs);
    }

    /// @notice A second rotation within 24 hours drops the first grace set early.
    function test_audit_secondRotationDropsGraceWindowEarly() public {
        _lock(1 ether);
        BridgeTypes.Transfer memory back =
            BridgeTypes.Transfer(ARB, address(minter), ETH, address(vault), bob, alice, 1 ether, 0);
        bytes[] memory sigs = _sign(vault, back, _keys(0, 1));

        address[] memory second = new address[](3);
        second[0] = address(0x1000);
        second[1] = address(0x2000);
        second[2] = address(0x3000);
        vm.prank(admin);
        ethSet.setValidators(second, 2);
        uint64 graceUntil = ethSet.previousEpochValidUntil();

        vm.warp(block.timestamp + 1 hours);
        address[] memory third = new address[](3);
        third[0] = address(0x4000);
        third[1] = address(0x5000);
        third[2] = address(0x6000);
        vm.prank(admin);
        ethSet.setValidators(third, 2);

        assertLt(block.timestamp, uint256(graceUntil));
        vm.expectRevert(abi.encodeWithSelector(ValidatorSet.SignerNotValidator.selector, vals[0]));
        vault.unlock(back, sigs);
    }

    /// @notice Deploy silently truncates ADMIN_DELAY above uint48 to a zero transfer delay.
    function test_audit_deployTruncatesAdminDelay() public {
        vm.chainId(ARB);
        _setDeployEnv(uint256(1) << 48, 18, address(0));
        Deploy deploy = new Deploy();
        (, BridgeMinter deployed) = deploy.deployDestination();
        assertEq(deployed.defaultAdminDelay(), 0);
    }

    /// @notice Deploy silently truncates WRAPPED_DECIMALS above uint8 to a zero-decimal token.
    function test_audit_deployTruncatesWrappedDecimals() public {
        vm.chainId(ARB);
        _setDeployEnv(1 days, 256, address(0));
        Deploy deploy = new Deploy();
        (, BridgeMinter deployed) = deploy.deployDestination();
        assertEq(deployed.wrapped().decimals(), 0);
    }

    /// @notice Both rescue paths move funds without emitting a bridge event.
    function test_audit_rescuePathsEmitNoBridgeEvents() public {
        _lock(1 ether);
        token.mint(address(vault), 5 ether);
        vm.recordLogs();
        vm.prank(admin);
        vault.rescueSurplus(bob, 5 ether);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i; i < logs.length; ++i) {
            assertTrue(logs[i].emitter != address(vault));
        }

        MockToken other = new MockToken();
        other.mint(address(vault), 3 ether);
        vm.recordLogs();
        vm.prank(admin);
        vault.rescueToken(IERC20(address(other)), bob, 3 ether);
        logs = vm.getRecordedLogs();
        for (uint256 i; i < logs.length; ++i) {
            assertTrue(logs[i].emitter != address(vault));
        }
    }

    /// @notice An inbound message with a zero sender is accepted when the quorum signs it.
    function test_audit_inboundZeroSenderAccepted() public {
        vm.chainId(ARB);
        BridgeTypes.Transfer memory t =
            BridgeTypes.Transfer(ETH, address(vault), ARB, address(minter), address(0), bob, 1 ether, 0);
        bytes[] memory sigs = _sign(minter, t, _keys(0, 1));
        minter.mint(t, sigs);
        assertEq(wrapped.balanceOf(bob), 1 ether);
        assertTrue(minter.processedNonces(0));
    }

    /// @notice `initDecimals` is repeatable after validation even though decimals cannot change.
    function test_audit_initDecimalsRepeatable() public {
        vm.chainId(ARB);
        vm.recordLogs();
        vm.prank(admin);
        minter.initDecimals(18);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        assertGt(logs.length, 0);
        assertTrue(minter.decimalsValidated());
    }

    /// @notice The vault constructor accepts a non-contract token and the vault then cannot lock.
    function test_audit_vaultAcceptsNonContractToken() public {
        vm.chainId(ETH);
        BridgeVault badVault = new BridgeVault(IERC20(alice), admin, 1 days, pauser, ethSet, ARB, CAP, WINDOW);
        assertEq(address(badVault.token()), alice);
        vm.prank(alice);
        vm.expectRevert();
        badVault.lock(bob, 1 ether, ARB);
    }
}
