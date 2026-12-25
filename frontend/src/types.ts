export type SentinelEvent = {
  id: string;
  lat: number;
  lon: number;
  type: "earthquake" | "fire" | "storm";
  label: string;
  txHash?: string;
  rawData?: any;
  source?: string;
  disaster_type?: string;
  description?: string;
};

export type Decision = {
  decision: "PAYOUT" | "DENY";
  confidence_score: number;
  reasoning: string;
  payout_amount_usdc: string;
  tx_hash?: string;
};
