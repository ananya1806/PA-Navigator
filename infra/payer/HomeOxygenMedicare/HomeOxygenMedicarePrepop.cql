// DTR pre-population for the HomeOxygenMedicare questionnaire.
// Answers only what structured data states outright. Anything that lives in notes (edema, whether oxygen
// improved an exercise desaturation) is left null for the provider's documentation step.
library HomeOxygenMedicarePrepop version '1.0.1'

using FHIR version '4.0.1'

include FHIRHelpers version '4.0.1' called FHIRHelpers

codesystem "LOINC": 'http://loinc.org'
codesystem "ICD10CM": 'http://hl7.org/fhir/sid/icd-10-cm'
codesystem "MeasurementContext": 'http://pa-navigator.example/CodeSystem/measurement-context'

code "PaO2": '2703-7' from "LOINC"
code "SaO2": '2708-6' from "LOINC"
code "SpO2": '59408-5' from "LOINC"
code "FiO2": '3150-0' from "LOINC"
code "Hematocrit": '4544-3' from "LOINC"
code "Context Code": 'context' from "MeasurementContext"

context Patient

define "O2 Tests":
  ([Observation: "PaO2"] union [Observation: "SaO2"] union [Observation: "SpO2"]) O
    where O.status.value in { 'final', 'amended', 'corrected' }

define function "Is ABG"(O Observation):
  exists (O.code.coding C where C.system.value = 'http://loinc.org' and C.code.value = '2703-7')

define function "Value Of"(O Observation):
  (O.value as FHIR.Quantity).value.value

define function "Taken"(O Observation):
  (O.effective as FHIR.dateTime).value

define function "Context Of"(O Observation):
  First(O.component C
    where exists (C.code.coding K where K.system.value = 'http://pa-navigator.example/CodeSystem/measurement-context'
                                    and K.code.value = 'context')
    return First((C.value as FHIR.CodeableConcept).coding).code.value)

define function "Room Air"(O Observation):
  First(O.component C
    where exists (C.code.coding K where K.system.value = 'http://loinc.org' and K.code.value = '3150-0')
    return (C.value as FHIR.Quantity).value.value = 21)

define function "Latest"(tests List<Observation>):
  Last(tests T sort by (effective as FHIR.dateTime).value)

// Arterial blood gas is preferred over oximetry when both exist (NCD 240.2).
define function "Preferred"(tests List<Observation>):
  Coalesce("Latest"(tests T where "Is ABG"(T)), "Latest"(tests))

define "Rest Test": "Preferred"("O2 Tests" O where "Context Of"(O) = 'rest')
define "Exercise Test": "Preferred"("O2 Tests" O where "Context Of"(O) = 'exercise')
define "Sleep Test": "Preferred"("O2 Tests" O where "Context Of"(O) = 'sleep')

define function "Group I Level"(O Observation):
  if O is null then false
  else if "Is ABG"(O) then "Value Of"(O) <= 55
  else "Value Of"(O) <= 88

// The test the request rests on: a qualifying rest test, else a qualifying exercise or sleep test,
// else the latest rest test (which may qualify under Group II, or not at all: the payer decides).
define "Qualifying Test":
  if "Group I Level"("Rest Test") then "Rest Test"
  else if "Group I Level"("Exercise Test") then "Exercise Test"
  else if "Group I Level"("Sleep Test") then "Sleep Test"
  else "Rest Test"

define "TestKind":
  if "Qualifying Test" is null then null
  else if "Is ABG"("Qualifying Test") then 'pao2'
  else 'spo2'

define "TestValue": "Value Of"("Qualifying Test")
define "TestDate": ToString(date from "Taken"("Qualifying Test"))
define "TestContext": "Context Of"("Qualifying Test")
define "TestRoomAir": "Room Air"("Qualifying Test")

define "ExerciseRestValue":
  if "TestContext" = 'exercise' then "Value Of"("Rest Test") else null

define "Hematocrit Value":
  "Value Of"("Latest"([Observation: "Hematocrit"] H where H.status.value in { 'final', 'amended', 'corrected' }))

define "Active Conditions":
  [Condition] C
    where exists (C.clinicalStatus.coding S where S.code.value = 'active')

define function "ICD10 Codes"(C Condition):
  C.code.coding K where K.system.value = 'http://hl7.org/fhir/sid/icd-10-cm' return K.code.value

// Pulmonary hypertension (I27.x) or cor pulmonale. Only a positive finding is asserted: no matching
// condition on the problem list is not evidence of absence, so it stays null.
define "CorPulmonale":
  if exists ("Active Conditions" C where exists (("ICD10 Codes"(C)) K where StartsWith(K, 'I27'))) then true
  else null

define "Diagnosis":
  First(Flatten("Active Conditions" C return (("ICD10 Codes"(C)) K where StartsWith(K, 'J'))))
