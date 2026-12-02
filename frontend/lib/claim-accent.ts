// A hand-picked palette of accent colors used to visually link a claim to the
// evidence cards that back it. Colors intentionally avoid the reds/greens
// already spent on verdict tone so the accent reads as identity, not judgment.
// Kept short: rotating past ~8 claims would make the pattern noisy anyway; a
// wrap-around is safer than adding more low-contrast colors.
const CLAIM_ACCENTS = [
  "#5b8def",
  "#8b5cf6",
  "#0ea5a5",
  "#f97316",
  "#ec4899",
  "#eab308",
  "#14b8a6",
  "#a855f7",
] as const;

export interface ClaimAccent {
  color: string;
  index: number;
}

export function getClaimAccent(index: number): ClaimAccent {
  const safeIndex = ((index % CLAIM_ACCENTS.length) + CLAIM_ACCENTS.length) % CLAIM_ACCENTS.length;
  return { color: CLAIM_ACCENTS[safeIndex], index: safeIndex };
}
