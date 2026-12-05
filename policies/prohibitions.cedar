// Hard limits. A forbid beats any permit, so nothing added elsewhere can undo these.
// An attempt at a T3 action, or any write by an LLM role, is audited as a security event.

@id("forbid.agents-write")
forbid (principal in Role::"llm_agent", action in Action::"AnyWrite", resource);

@id("forbid.t3-actions")
forbid (
  principal,
  action in [Action::"ehr.write", Action::"order.modify", Action::"request.withdraw", Action::"sign"],
  resource
);

// The kill switch: no model calls, no submissions.
@id("forbid.autonomy-off")
forbid (principal, action in [Action::"llm.complete", Action::"pas.submit"], resource)
when { context.autonomy_mode == "off" };

// Per-case budget (§5.6): a case that needs more than this is a case for a person.
@id("forbid.llm-budget")
forbid (principal, action == Action::"llm.complete", resource)
when { context.llm_calls >= 25 || context.llm_tokens >= 60000 };
