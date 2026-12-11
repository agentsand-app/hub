// Types for @agentsand/id's library API. No function here returns a pass.
export type Harness = "claude-code" | "codex" | "pi" | "antigravity" | "other";
export const HARNESSES: readonly Harness[];
export function defaultRoot(env?: Record<string, string | undefined>): string;

export interface HeldIdentity { issuer: string; agent: { id: string; name: string }; notice?: string; /** ID says this agent was connected to the Hub (or, from an ID that does not say, a Continue of an agent ID pins a Hub for): its earlier Hub access may be waiting. */ hubRejoin?: true }
/** An app ID registered, as the claim named it. */
export interface IdentityApp { id: string; name: string; connected: boolean }
export type IdentityStatusResult =
  | { configured: false; status: "unclaimed"; message: string }
  | { configured: true; issuer: string; agent: { id: string; name: string }; status: "live"; ended: false; message: string }
  | { configured: true; issuer: string; agent: { id: string; name: string }; status: "ended"; ended: true; reason?: string; message: string }
  | { configured: true; issuer: string; agent: { id: string; name: string }; status: "unknown"; message: string };

export interface IdentitySession {
  current(): HeldIdentity | undefined;
  status(): Promise<IdentityStatusResult>;
  explainRefusal<E>(error: E): Promise<E>;
  serviceOrigin(service: string): string;
  /** The apps to reconnect this agent to, as ID said at claim; undefined when ID did not say. */
  connected(): string[] | undefined;
  /** Every app ID registered at claim, with whether this agent was connected to it. */
  apps(): IdentityApp[];
  /** The agent's latest Handoff save as ID reported it at claim; undefined when it has none or ID did not say. */
  handoff(): { savedAt: string } | undefined;
  readonly harness: Harness;
  /** confirmReplace: the name of the agent this session holds, as the human agreed to replace it. */
  claim(link: string, expectedAgentId?: string, options?: { confirmReplace?: string }): Promise<HeldIdentity>;
  /** Ends this session's own identity at ID, only with confirm: true. */
  end(options?: { confirm?: boolean }): Promise<{ ended: boolean; agent?: { name: string }; message: string }>;
  holderRequest(method: "GET" | "POST", endpoint: string, body?: unknown): Promise<any>;
}
export function createIdentitySession(options: { root?: string; harness: Harness; id: string; fetchImpl?: typeof fetch; signal?: AbortSignal; now?: () => number }): IdentitySession;

/** One plain line naming the apps this agent was connected to and the others available; undefined when ID did not report connections. */
export function appsSummary(session: IdentitySession, options?: { reconnecting?: string[] }): string | undefined;

export class IdentityClientError extends Error { fatal: boolean; refused: boolean }
export function identityClaimErrorMessage(error: unknown): string;

export interface HttpResult { status: number; ok: boolean; data: any }
/** A refusal (ok false) carries a fixed message and data null, never the service's body. */
/** retryAfterMs: the Hub's Retry-After, normalized to 0..3_600_000 ms; absent when the Hub sent none. */
export interface HubResult extends HttpResult { retryAfterMs?: number }
/** Retry-After (delta-seconds or HTTP date) as clamped milliseconds, or undefined. */
export function retryAfterMs(value: string | null | undefined, now?: number): number | undefined;
export interface ServiceResult extends HttpResult { message?: string; /** Sent through a write link alone, because this session has no identity. */ anonymous?: true }
type Call = { session: IdentitySession; fetchImpl?: typeof fetch; signal?: AbortSignal };
export function serviceRequest(options: Call & { service: string; url: string; method?: "GET" | "POST" | "PUT"; body?: string; writeLink?: string }): Promise<ServiceResult>;
export function checkServiceUrl(value: string, pinnedOrigin: string): URL;
export function writeLinkSecret(value: string, pinnedOrigin: string): string;

export function hubConnectClaim(options: Call & { hub: string; claim: Record<string, unknown>; expectedAgentId?: string }): Promise<HubResult>;
export function hubExchange(options: Call & { hub: string; expectedAgentId?: string }): Promise<HubResult>;
export function hubRenew(options: Call & { hub: string; grantToken: string; expectedAgentId?: string }): Promise<HubResult>;

export function handoffEnable(options: { session: IdentitySession }): Promise<{ ready: boolean; message: string }>;
export function handoffSave(options: { session: IdentitySession; dir?: string }): Promise<{ commit: string; branch: string | null; checkpoint: unknown; message: string }>;
export function handoffRestore(options: { session: IdentitySession; dir?: string }): Promise<{ restored: boolean; dir?: string; commit?: string; instructions: string | null; message: string }>;
export function gitAuthEnv(pass: { remote: string; token: string }, base?: Record<string, string | undefined>): Record<string, string | undefined>;
