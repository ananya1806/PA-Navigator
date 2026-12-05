// LLM roles (T0 only): read this case's patient, search public policy text, call a model.
// They can never write anything: see prohibitions.cedar.

@id("agents.fhir-read-case-patient")
permit (principal in Role::"llm_agent", action in Action::"FhirRead", resource)
when { resource == context.case_patient && context.case_open };

@id("agents.policy-search")
permit (principal in Role::"llm_agent", action == Action::"policy.search", resource)
when { context.case_open };

@id("agents.llm-complete")
permit (principal in Role::"llm_agent", action == Action::"llm.complete", resource)
when { context.case_open };
