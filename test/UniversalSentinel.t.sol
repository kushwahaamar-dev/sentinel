// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {UniversalSentinel, IERC20} from "../contracts/UniversalSentinel.sol";

interface Vm {
    function prank(address) external;
    function expectRevert(bytes4) external;
}

contract MockERC20 is IERC20 {
    mapping(address => uint256) public override balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;
    uint8 public constant override decimals = 6;

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }

    function transfer(address to, uint256 amount) external override returns (bool) {
        if (balanceOf[msg.sender] < amount) return false;
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external override returns (bool) {
        if (balanceOf[from] < amount || allowance[from][msg.sender] < amount) return false;
        allowance[from][msg.sender] -= amount;
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

/// @notice Stateful handler for Foundry invariant testing of UniversalSentinel.
contract SentinelHandler {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    UniversalSentinel public vault;
    MockERC20 public token;
    address public treasury;
    address public officer;
    address public recipient;

    uint256 public ghostTotalFunded;
    uint256 public ghostTotalDisbursed;
    uint256 public ghostTotalSwept;
    uint256 public ghostMaxSinglePayout;

    constructor(
        UniversalSentinel _vault,
        MockERC20 _token,
        address _treasury,
        address _officer,
        address _recipient
    ) {
        vault = _vault;
        token = _token;
        treasury = _treasury;
        officer = _officer;
        recipient = _recipient;
    }

    function fund(uint256 amount) external {
        amount = (amount % 100_000e6) + 1;
        token.mint(address(this), amount);
        token.approve(address(vault), amount);
        vault.fund(amount);
        ghostTotalFunded += amount;
    }

    function disburse(uint256 amount) external {
        uint256 bal = vault.currentBalance();
        if (bal == 0) return;
        uint256 cap = vault.maxPayout();
        uint256 limit = bal < cap ? bal : cap;
        amount = (amount % limit) + 1;

        vm.prank(officer);
        vault.disbursePayout(recipient, amount, "parametric trigger");
        ghostTotalDisbursed += amount;
        if (amount > ghostMaxSinglePayout) {
            ghostMaxSinglePayout = amount;
        }
    }

    function sweep(uint256 amount) external {
        uint256 bal = vault.currentBalance();
        if (bal == 0) return;
        amount = (amount % bal) + 1;

        vm.prank(treasury);
        vault.emergencySweep(amount, treasury);
        ghostTotalSwept += amount;
    }
}

contract UniversalSentinelTest {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    MockERC20 internal token;
    UniversalSentinel internal vault;
    SentinelHandler internal handler;

    address internal constant TREASURY = address(0xA11CE);
    address internal constant OFFICER = address(0xB0B);
    address internal constant NGO = address(0xCAFE);
    address internal constant ATTACKER = address(0xBAD);
    uint256 internal constant MAX_PAYOUT = 10_000e6;

    function setUp() public {
        token = new MockERC20();
        vault = new UniversalSentinel(address(token), TREASURY, OFFICER, MAX_PAYOUT);
        handler = new SentinelHandler(vault, token, TREASURY, OFFICER, NGO);
    }

    function test_ConstructorRejectsZeroAddresses() public {
        vm.expectRevert(UniversalSentinel.ZeroAddress.selector);
        new UniversalSentinel(address(0), TREASURY, OFFICER, MAX_PAYOUT);

        vm.expectRevert(UniversalSentinel.ZeroAddress.selector);
        new UniversalSentinel(address(token), address(0), OFFICER, MAX_PAYOUT);

        vm.expectRevert(UniversalSentinel.ZeroAddress.selector);
        new UniversalSentinel(address(token), TREASURY, address(0), MAX_PAYOUT);
    }

    function testFuzz_UnauthorizedCannotDisburse(address caller, uint256 amount) public {
        if (caller == OFFICER) return;
        amount = (amount % MAX_PAYOUT) + 1;
        token.mint(address(this), amount);
        token.approve(address(vault), amount);
        vault.fund(amount);

        vm.prank(caller);
        vm.expectRevert(UniversalSentinel.Unauthorized.selector);
        vault.disbursePayout(NGO, amount, "unauthorized");
    }

    function testFuzz_PayoutAboveCapReverts(uint256 excess) public {
        excess = (excess % 1_000_000e6) + 1;
        uint256 amount = MAX_PAYOUT + excess;
        token.mint(address(this), amount);
        token.approve(address(vault), amount);
        vault.fund(amount);

        vm.prank(OFFICER);
        vm.expectRevert(UniversalSentinel.AmountTooHigh.selector);
        vault.disbursePayout(NGO, amount, "over cap");
    }

    function test_ZeroAddressAndZeroAmountRevert() public {
        vm.expectRevert(UniversalSentinel.ZeroAmount.selector);
        vault.fund(0);

        vm.prank(OFFICER);
        vm.expectRevert(UniversalSentinel.ZeroAddress.selector);
        vault.disbursePayout(address(0), 100e6, "zero addr");

        vm.prank(OFFICER);
        vm.expectRevert(UniversalSentinel.ZeroAmount.selector);
        vault.disbursePayout(NGO, 0, "zero amt");

        vm.prank(TREASURY);
        vm.expectRevert(UniversalSentinel.ZeroAddress.selector);
        vault.setRiskOfficer(address(0));
    }

    function testFuzz_UnauthorizedCannotSweepOrRotateOfficer(address caller) public {
        if (caller == TREASURY) return;
        vm.prank(caller);
        vm.expectRevert(UniversalSentinel.Unauthorized.selector);
        vault.setRiskOfficer(ATTACKER);

        vm.prank(caller);
        vm.expectRevert(UniversalSentinel.Unauthorized.selector);
        vault.emergencySweep(1, ATTACKER);
    }

    function testFuzz_ConservationOfFunds(uint256 fundAmt, uint256 payAmt, uint256 sweepAmt) public {
        fundAmt = (fundAmt % 100_000e6) + 1;
        token.mint(address(this), fundAmt);
        token.approve(address(vault), fundAmt);
        vault.fund(fundAmt);

        uint256 maxPay = fundAmt < MAX_PAYOUT ? fundAmt : MAX_PAYOUT;
        payAmt = (payAmt % maxPay) + 1;
        vm.prank(OFFICER);
        vault.disbursePayout(NGO, payAmt, "quake");

        uint256 remaining = vault.currentBalance();
        assert(remaining == fundAmt - payAmt);
        assert(token.balanceOf(NGO) == payAmt);

        if (remaining > 0) {
            sweepAmt = (sweepAmt % remaining) + 1;
            vm.prank(TREASURY);
            vault.emergencySweep(sweepAmt, TREASURY);
            assert(vault.currentBalance() == fundAmt - payAmt - sweepAmt);
            assert(token.balanceOf(TREASURY) == sweepAmt);
        }
    }

    /// @notice Foundry stateful invariant: vault balance always equals funded - disbursed - swept.
    function invariant_VaultConservationAndCap() public view {
        uint256 funded = handler.ghostTotalFunded();
        uint256 disbursed = handler.ghostTotalDisbursed();
        uint256 swept = handler.ghostTotalSwept();
        assert(disbursed + swept <= funded);
        assert(vault.currentBalance() == funded - disbursed - swept);
        assert(handler.ghostMaxSinglePayout() <= vault.maxPayout());
        assert(vault.riskOfficer() != address(0));
    }
}
