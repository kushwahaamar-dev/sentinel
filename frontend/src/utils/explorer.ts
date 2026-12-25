export const txExplorerUrl = (hash: string): string =>
  hash.startsWith("0x") ? `https://etherscan.io/tx/${hash}` : `https://solscan.io/tx/${hash}`;
