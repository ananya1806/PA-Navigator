// Deterministic services.

@id("services.workflow-fhir-read")
permit (principal == Service::"workflow", action in Action::"FhirRead", resource)
when { resource == context.case_patient };

@id("services.workflow-policy-search")
permit (principal == Service::"workflow", action == Action::"policy.search", resource);

// T2: only the Commit Service submits, and only a bundle a reviewer approved by its exact hash.
@id("services.commit-submit-approved")
permit (principal == Service::"commit", action == Action::"pas.submit", resource)
when {
  context.approval_present &&
  context.approval_hash == context.bundle_hash &&
  ["clinician", "pa_coordinator"].contains(context.approver_role)
};
