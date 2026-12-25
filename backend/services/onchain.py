import logging
from typing import Optional

from eth_account import Account
from web3 import Web3
from web3.contract.contract import Contract

from backend.config import get_settings

logger = logging.getLogger(__name__)

UNIVERSAL_SENTINEL_ABI = [
    {
        "inputs": [
            {"internalType": "address", "name": "to", "type": "address"},
            {"internalType": "uint256", "name": "amount", "type": "uint256"},
            {"internalType": "string", "name": "reason", "type": "string"},
        ],
        "name": "disbursePayout",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    }
]


RECEIPT_TIMEOUT_SECONDS = 120


class PayoutNotBroadcast(Exception):
    """Failed before the transaction was sent to the network. Nothing was paid; safe to retry."""


class PayoutOutcomeUnknown(Exception):
    """The transaction may have been broadcast and may still land. tx_hash is set once it is known."""

    def __init__(self, message: str, tx_hash: Optional[str] = None) -> None:
        super().__init__(message)
        self.tx_hash = tx_hash


class PayoutReverted(Exception):
    """The transaction was mined and failed. Nothing was paid."""

    def __init__(self, tx_hash: str) -> None:
        super().__init__(f"transaction {tx_hash} reverted")
        self.tx_hash = tx_hash


def _hex(value) -> str:
    text = value.hex() if hasattr(value, "hex") else str(value)
    return text if text.startswith("0x") else "0x" + text


class PayoutTransactor:
    """Signs and submits payout transactions to the UniversalSentinel contract."""

    def __init__(
        self, rpc_url: str, contract_address: str, chain_id: int, max_fee_gwei: float = 30.0, w3: Optional[Web3] = None
    ) -> None:
        self.settings = get_settings()
        if not self.settings.sentinel_private_key:
            raise ValueError("SENTINEL_PRIVATE_KEY not configured")

        self.w3 = w3 or Web3(Web3.HTTPProvider(rpc_url))
        self.contract: Contract = self.w3.eth.contract(address=Web3.to_checksum_address(contract_address), abi=UNIVERSAL_SENTINEL_ABI)
        self.account = Account.from_key(self.settings.sentinel_private_key)
        self.chain_id = chain_id
        self.max_fee_gwei = max_fee_gwei

    def build_payout_tx(self, to_address: str, amount_units: int, reason: str, gas_limit: int = 300000) -> dict:
        tx = self.contract.functions.disbursePayout(
            Web3.to_checksum_address(to_address),
            amount_units,
            reason,
        ).build_transaction(
            {
                "from": self.account.address,
                "nonce": self.w3.eth.get_transaction_count(self.account.address, "pending"),
                "gas": gas_limit,
                "maxFeePerGas": self.w3.to_wei(self.max_fee_gwei, "gwei"),
                "maxPriorityFeePerGas": self.w3.to_wei(1.5, "gwei"),
                "chainId": self.chain_id,
            }
        )
        return tx

    def sign_payout(self, to_address: str, amount_units: int, reason: str, gas_limit: int = 300000) -> tuple[bytes, str]:
        """Returns the signed raw transaction and its hash."""
        tx = self.build_payout_tx(to_address, amount_units, reason, gas_limit)
        signed = self.account.sign_transaction(tx)
        logger.info("Signed payout tx to %s for %s units", to_address, amount_units)
        return bytes(signed.raw_transaction), _hex(signed.hash)

    def broadcast_payout(self, to_address: str, amount_units: int, reason: str, gas_limit: int = 300000) -> str:
        """Send the payout and return its tx hash. This does not mean it was paid: see wait_for_receipt.

        PayoutNotBroadcast: failed while building or signing, nothing left this process.
        PayoutOutcomeUnknown: the send call failed; the node may still have accepted it.
        """
        try:
            raw_tx, tx_hash = self.sign_payout(to_address, amount_units, reason, gas_limit)
        except Exception as exc:
            raise PayoutNotBroadcast(str(exc)) from exc
        try:
            self.w3.eth.send_raw_transaction(raw_tx)
        except Exception as exc:
            logger.error("send_raw_transaction failed for %s: %s", tx_hash, exc)
            raise PayoutOutcomeUnknown(f"send failed: {exc}", tx_hash=tx_hash) from exc
        return tx_hash

    def wait_for_receipt(self, tx_hash: str, timeout: float = RECEIPT_TIMEOUT_SECONDS) -> None:
        """Return only if the transaction was mined successfully.

        PayoutReverted: mined with a failure status, nothing was paid.
        PayoutOutcomeUnknown: no answer within the timeout (or the lookup failed); it may still land.
        """
        try:
            receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout, poll_latency=2)
        except Exception as exc:
            raise PayoutOutcomeUnknown(f"no receipt within {timeout}s: {exc}", tx_hash=tx_hash) from exc
        if receipt["status"] != 1:
            raise PayoutReverted(tx_hash)


class PayoutMismatch(Exception):
    """The transaction exists but is not the payout it was claimed to be."""


VERIFY_RECEIPT_WAIT_SECONDS = 15


def verify_payout_tx(
    tx_hash: str,
    *,
    rpc_url: str,
    contract_address: str,
    to_address: str,
    amount_units: int,
    timeout: float = VERIFY_RECEIPT_WAIT_SECONDS,
    w3: Optional[Web3] = None,
) -> None:
    """Return only if tx_hash is a successful disbursePayout on the payout contract for this recipient and amount.

    Raises PayoutMismatch when the transaction is something else, and any
    other exception when the chain cannot be asked or does not answer in time.
    """
    w3 = w3 or Web3(Web3.HTTPProvider(rpc_url))
    contract = w3.eth.contract(address=Web3.to_checksum_address(contract_address), abi=UNIVERSAL_SENTINEL_ABI)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout, poll_latency=1)
    if receipt["status"] != 1:
        raise PayoutMismatch(f"transaction {tx_hash} was mined but failed")
    tx = w3.eth.get_transaction(tx_hash)
    if not tx["to"] or Web3.to_checksum_address(tx["to"]) != contract.address:
        raise PayoutMismatch(f"transaction {tx_hash} was not sent to the payout contract")
    try:
        function, args = contract.decode_function_input(tx["input"])
    except Exception as exc:
        raise PayoutMismatch(f"transaction {tx_hash} is not a payout call") from exc
    if function.fn_name != "disbursePayout":
        raise PayoutMismatch(f"transaction {tx_hash} is not a payout call")
    if Web3.to_checksum_address(args["to"]) != Web3.to_checksum_address(to_address):
        raise PayoutMismatch(f"transaction {tx_hash} paid a different recipient")
    if int(args["amount"]) != int(amount_units):
        raise PayoutMismatch(f"transaction {tx_hash} paid a different amount")
