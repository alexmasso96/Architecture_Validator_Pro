import type { ChatContextBreakdown, ChatToolUse, ChatUsage, ProviderUsage } from "../api/types";

// What an agent's work cost and what it looked up, shown the same way wherever
// the agent runs: AI Chat, Target Tests and AI Generation.

export function fmtTokens(n: number | undefined | null): string {
  if (!n) return "0";
  if (n < 1000) return String(n);
  if (n < 100_000) return `${(n / 1000).toFixed(1)}k`;
  if (n < 1_000_000) return `${Math.round(n / 1000)}k`;
  return `${(n / 1_000_000).toFixed(1)}M`;
}

export function fmtCredits(n: number | undefined): string {
  if (!n) return "0";
  return Number.isInteger(n) ? String(n) : n.toFixed(2);
}

const TOOL_VERB: Record<string, string> = {
  find_symbols: "Looked for",
  find_references: "Uses of",
  get_ports: "Ports",
  read_file: "Read",
  list_files: "Listed files",
  search_code: "Searched",
  get_function: "Looked up",
  get_call_graph: "Call graph of",
  get_mind_map: "Read the mind map",
  get_requirements: "Read the requirements",
  get_diff: "Read the diff",
};

export function toolLabel(t: ChatToolUse): { verb: string; arg: string } {
  const a = t.args ?? {};
  const arg = String(a.path ?? a.query ?? (Array.isArray(a.names) ? a.names.join(", ") : a.names) ?? a.name ?? a.pattern ?? a.filter ?? a.file_path ?? "");
  return { verb: TOOL_VERB[t.name] ?? t.name, arg };
}

export function addUsage(a: Partial<ChatUsage>, b: Partial<ChatUsage>): ChatUsage {
  const credits: Record<string, number> = { ...(a.credits ?? {}) };
  for (const [k, v] of Object.entries(b.credits ?? {})) credits[k] = (credits[k] ?? 0) + v;
  return {
    input_tokens: (a.input_tokens ?? 0) + (b.input_tokens ?? 0),
    output_tokens: (a.output_tokens ?? 0) + (b.output_tokens ?? 0),
    cached_tokens: (a.cached_tokens ?? 0) + (b.cached_tokens ?? 0),
    requests: (a.requests ?? 0) + (b.requests ?? 0),
    credits,
    last_input_tokens: b.last_input_tokens ?? a.last_input_tokens,
  };
}

/** "8.6k new + 23k cached in · 775 out": a request repeats the whole
 *  conversation, so one total made a short question look enormous. */
export function tokenText(u: Partial<ChatUsage>): string {
  const cached = u.cached_tokens ?? 0;
  const fresh = Math.max(0, (u.input_tokens ?? 0) - cached);
  return (cached ? `${fmtTokens(fresh)} new + ${fmtTokens(cached)} cached in` : `${fmtTokens(fresh)} in`)
    + ` · ${fmtTokens(u.output_tokens)} out`;
}

export const TOKEN_HELP =
  "Tokens over all the model requests. The agent sends the conversation again after each lookup; "
  + "the part the provider had cached costs a fraction of new input.";

/** Credits spent, marked ≈ when they are the change in the account's balance
 *  rather than what Copilot reported for these requests. */
export function creditText(credits: Record<string, number> | undefined): string {
  const exact = credits?.ai_credits ?? 0;
  // One request can move several of the plan's quotas: count one of them.
  const estimated = credits?.premium_interactions || credits?.chat || 0;
  const total = exact + estimated;
  if (!total) return "";
  const shown = total < 0.01 ? "<0.01" : fmtCredits(total);
  return `${estimated ? "≈" : ""}${shown} credit${total === 1 ? "" : "s"}`;
}

// ===========================================================================
// Context meter (ring) and credits
// ===========================================================================
export function ContextMeter({
  estimate,
  lastInput,
  live,
}: {
  estimate: ChatContextBreakdown | null;
  lastInput?: number;
  /** While answering: what the provider counted for the latest request. */
  live?: number;
}) {
  if (!estimate) return null;
  const used = live || estimate.total;
  const pct = estimate.window ? Math.min(1, used / estimate.window) : 0;
  const r = 7;
  const c = 2 * Math.PI * r;
  const tone = pct > 0.9 ? "bad" : pct > 0.7 ? "warn" : "ok";
  const tip = [
    `Context: ${live ? "" : "~"}${fmtTokens(used)} of ${fmtTokens(estimate.window)} tokens (${Math.round(pct * 100)}%)`,
    `  Rules & agent: ${fmtTokens(estimate.system)}`,
    `  Mind map: ${fmtTokens(estimate.mind_map)}`,
    `  Tool definitions: ${fmtTokens(estimate.tools)}`,
    `  Conversation: ${fmtTokens(estimate.history)}`,
    lastInput ? `Last request (as the provider counted it, incl. tool results): ${fmtTokens(lastInput)}` : "",
    estimate.dropped ? `Oldest ${estimate.dropped} message(s) left out to fit.` : "",
  ]
    .filter(Boolean)
    .join("\n");
  return (
    <span className={`chat-ctx ${tone}`} title={tip}>
      <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden>
        <circle cx="9" cy="9" r={r} className="chat-ctx-bg" />
        <circle
          cx="9"
          cy="9"
          r={r}
          className="chat-ctx-fg"
          strokeDasharray={`${c * pct} ${c}`}
          transform="rotate(-90 9 9)"
        />
      </svg>
      {fmtTokens(used)}/{fmtTokens(estimate.window)}
    </span>
  );
}

export function CreditsBar({
  providerId,
  usage,
  session,
  onRefresh,
}: {
  providerId: string;
  usage: ProviderUsage | null;
  session: Partial<ChatUsage>;
  onRefresh: () => void;
}) {
  const tokens = `${tokenText(session)} · ${session.requests ?? 0} request${session.requests === 1 ? "" : "s"}`;
  let account: React.ReactNode = null;
  if (usage?.kind === "quota") {
    if (!usage.signed_in) account = <span>Copilot: not signed in</span>;
    else {
      const chat = usage.quotas?.chat;
      const prem = usage.quotas?.premium_interactions;
      const parts: string[] = [];
      if (chat) parts.push(chat.unlimited ? "Chat: unlimited" : `Chat credits: ${fmtCredits(chat.remaining)}/${fmtCredits(chat.entitlement)} left`);
      if (prem && prem.has_quota) parts.push(prem.unlimited ? "Premium: unlimited" : `${usage.token_based_billing ? "AI credits" : "Premium"}: ${fmtCredits(prem.remaining)}/${fmtCredits(prem.entitlement)} left`);
      account = (
        <span title={`Plan: ${usage.plan || "?"}${usage.sku ? ` (${usage.sku})` : ""}${usage.reset_date ? `\nResets on ${usage.reset_date}` : ""}`}>
          {parts.join(" · ") || "Copilot"}
          {usage.reset_date ? ` · resets ${usage.reset_date}` : ""}
        </span>
      );
    }
  } else if (usage?.kind === "local") {
    account = <span>Self-hosted — no credits</span>;
  } else if (usage?.kind === "tokens") {
    account = <span title="This provider doesn't report a balance; the chat counts tokens.">Billed per token</span>;
  }
  const spent = creditText(session.credits);
  return (
    <div className="chat-credits">
      <span className="chat-credits-acct">
        {account}
        {providerId === "copilot" && (
          <button className="chat-mini-btn" title="Refresh credits" onClick={onRefresh}>⟳</button>
        )}
      </span>
      <span className="chat-credits-sess" title={TOKEN_HELP}>
        This chat: {spent ? `${spent} · ` : ""}
        {tokens}
      </span>
    </div>
  );
}
