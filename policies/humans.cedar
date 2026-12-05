// People, by Keycloak role. Separation of duties: reviewers decide cases; admins change the
// autonomy mode but don't approve; auditors read everything and change nothing.

@id("humans.view-queue")
permit (principal, action == Action::"queue.view", resource)
when { principal in [Role::"clinician", Role::"pa_coordinator", Role::"auditor", Role::"admin"] };

@id("humans.view-case")
permit (principal, action == Action::"case.view", resource)
when { principal in [Role::"clinician", Role::"pa_coordinator", Role::"auditor", Role::"admin"] };

@id("humans.reviewers-decide")
permit (principal, action == Action::"case.decide", resource)
when { principal in [Role::"clinician", Role::"pa_coordinator"] };

@id("humans.audit-view")
permit (principal, action == Action::"audit.view", resource)
when { principal in [Role::"auditor", Role::"admin"] };

@id("humans.admin-autonomy")
permit (principal in Role::"admin", action == Action::"autonomy.set", resource);
