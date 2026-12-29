export const VISIBLE_WAIT_MS: number;
export const AUTO_RETRY_BUDGET_MS: number;
export const RETURN_READ_BUDGET_MS: number;
export const AUTO_RETRY_DELAYS_MS: readonly number[];
export const IDLE_PREFER_DELAY_MS: number;
export type RereadMode = 'idle-prefer' | 'cache-only';
export interface RetryState { reached?: boolean; idle?: boolean; idlePreferUsed?: boolean; elapsedMs?: number }
export interface AutoRetryPlan { delay: number; cacheOnly: boolean; mode: RereadMode }
export function isTransient(failure: string): boolean;
export function mayHaveReachedBackend(failure: string): boolean;
export function backendIdle(error: unknown): boolean;
export function rereadMode(failure: string, state?: RetryState): RereadMode;
export function autoRetryPlan(failure: string, attemptsDone: number, state?: RetryState): AutoRetryPlan | null;
