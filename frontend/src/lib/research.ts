/** Shared Claim evidence-level choices (matches backend EvidenceLevel E0–E4). */
export const EVIDENCE_LEVEL_OPTIONS = [
  { value: 'E0', label: 'E0（未验证）' },
  { value: 'E1', label: 'E1' },
  { value: 'E2', label: 'E2' },
  { value: 'E3', label: 'E3' },
  { value: 'E4', label: 'E4' },
] as const

export type EvidenceLevel = (typeof EVIDENCE_LEVEL_OPTIONS)[number]['value']
