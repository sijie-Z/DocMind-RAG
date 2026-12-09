/** Type declarations for scripts/check-naive-imports.mjs (Vitest gate tests). */

export interface MissingNaiveComponent {
  tag: string
  where: string
}

export interface MissingNaiveProblem {
  file: string
  missing: MissingNaiveComponent[]
}

export interface GlobalNaiveRegistrationProblem {
  file: string
  message: string
}

export interface NaiveImportGateResult {
  checkedFiles: number
  checkedRefs: number
  problems: MissingNaiveProblem[]
  providerWarnings: string[]
  globalRegistrationProblems: GlobalNaiveRegistrationProblem[]
  scannedPaths: string[]
}

export interface NaiveImportSourceEntry {
  path: string
  content: string
}

export const DEFAULT_SRC: string

export function scanSources(entries: NaiveImportSourceEntry[]): NaiveImportGateResult

export function scanSourceDir(dir?: string): NaiveImportGateResult

export function exitCodeFor(result: NaiveImportGateResult): number
