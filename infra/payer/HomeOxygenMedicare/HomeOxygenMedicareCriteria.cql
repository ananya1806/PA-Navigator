// NCD 240.2 v2 criteria over a completed HomeOxygenMedicare QuestionnaireResponse.
// Pure logic, no FHIR construction, so it can also run in the provider's CQL sidecar: the parity test
// (tests/integration/test_criteria_parity.py) checks the provider's Python rules give the same answer.
library HomeOxygenMedicareCriteria version '1.0.1'

using FHIR version '4.0.1'

include FHIRHelpers version '4.0.1' called FHIRHelpers

context Patient

define "Questionnaire URL": 'http://pa-navigator.example/fhir/Questionnaire/home-o2-medicare'

define "Response":
  First([QuestionnaireResponse] Q where StartsWith(Q.questionnaire.value, "Questionnaire URL"))

define function "Answer"(linkId String):
  First(("Response".item I where I.linkId.value = linkId) A return First(A.answer).value)

define "Kind": ("Answer"('test.kind') as FHIR.Coding).code.value
define "Value": ("Answer"('test.value') as FHIR.decimal).value
define "Context": ("Answer"('test.context') as FHIR.Coding).code.value
define "On Room Air": ("Answer"('test.room_air') as FHIR.boolean).value
define "Exercise Rest Value": ("Answer"('ex.rest_value') as FHIR.decimal).value
define "Oxygen Improves Exercise": ("Answer"('ex.o2_improves') as FHIR.boolean).value
define "Edema": ("Answer"('g2.edema') as FHIR.boolean).value
define "Cor Pulmonale": ("Answer"('g2.cor_pulmonale') as FHIR.boolean).value
define "Hematocrit": ("Answer"('g2.hct') as FHIR.decimal).value

define "Group I Level":
  ("Kind" = 'pao2' and "Value" <= 55) or ("Kind" = 'spo2' and "Value" <= 88)

define "Group II Level":
  ("Kind" = 'pao2' and "Value" >= 56 and "Value" <= 59) or ("Kind" = 'spo2' and "Value" = 89)

define "Exercise Rest Normal":
  ("Kind" = 'pao2' and "Exercise Rest Value" >= 56) or ("Kind" = 'spo2' and "Exercise Rest Value" >= 89)

define "Group I":
  "On Room Air" is true and "Group I Level" and (
    "Context" in { 'rest', 'sleep' }
    or ("Context" = 'exercise' and "Exercise Rest Normal" and "Oxygen Improves Exercise" is true))

define "Group II Condition": "Edema" is true or "Cor Pulmonale" is true or "Hematocrit" > 56

define "Group II": "On Room Air" is true and "Group II Level" and "Group II Condition"

define "Qualifies": "Group I" or "Group II"

// Denied only on a complete, unambiguous picture.
define "Clearly Does Not Qualify":
  "On Room Air" is true and "Kind" is not null and "Value" is not null and "Context" is not null and (
    (not "Group I Level" and not "Group II Level")
    or ("Group II Level" and "Edema" is false and "Cor Pulmonale" is false
        and "Hematocrit" is not null and "Hematocrit" <= 56)
    or ("Context" = 'exercise' and "Group I Level" and "Exercise Rest Value" is not null
        and ("Exercise Rest Normal" is false or "Oxygen Improves Exercise" is false)))

define "Decision":
  if "Response" is null then 'none'
  else if "Qualifies" then 'approve'
  else if "Clearly Does Not Qualify" then 'deny'
  else 'pend'
