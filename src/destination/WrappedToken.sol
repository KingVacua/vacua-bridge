// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";

/// @title WrappedToken (destination leg representation)
/// @notice Single responsibility: an ERC-20 whose supply only the bridge that deployed it can change.
/// @dev The minter is fixed at construction (`msg.sender`) and can never be changed, so there is
///      no admin key on the token itself that could mint unbacked supply.
contract WrappedToken is ERC20 {
    error OnlyBridge();

    address public immutable bridge;
    uint8 private immutable _decimals;

    constructor(string memory name_, string memory symbol_, uint8 decimals_) ERC20(name_, symbol_) {
        bridge = msg.sender;
        _decimals = decimals_;
    }

    modifier onlyBridge() {
        if (msg.sender != bridge) revert OnlyBridge();
        _;
    }

    function decimals() public view override returns (uint8) {
        return _decimals;
    }

    function mint(address to, uint256 amount) external onlyBridge {
        _mint(to, amount);
    }

    /// @dev The bridge only ever calls this with `from == msg.sender` of its own `burn`.
    function burn(address from, uint256 amount) external onlyBridge {
        _burn(from, amount);
    }
}
