// HomeOxygenMedicare: our payer rule for HCPCS E0424, written against NCD 240.2 v2 (2021-09-27).
//
// Two contexts, one library:
//   CRD (order-sign, no QuestionnaireResponse in the data): PA needed, clinical documentation via our
//     questionnaire.
//   PAS ($submit, the request bundle is the data): read the attached QuestionnaireResponse and decide.
//     meets Group I or Group II            -> doc satisfied ('no-doc')        -> A1
//     test on room air clearly above both  -> 'not-covered'                     -> not certified
//     anything missing or contradictory    -> ask for more documentation       -> A4 (pended)
//   E0431 (portable add-on) needs no prior authorization in this synthetic plan.
// The criteria themselves live in HomeOxygenMedicareCriteria.
// The provider side never sees this logic; it learns the outcome from the ClaimResponse.
library HomeOxygenMedicareRule version '1.0.1'

using FHIR version '4.0.1'

include FHIRHelpers version '4.0.1' called FHIRHelpers
include CRDHelpers version '1.0.0' called CRD
include CoverageExtensions version '1.0.0' called Ext
include HomeOxygenMedicareCriteria version '1.0.1' called Criteria

context Patient

define "Assertion Prefix": 'home-oxygen-medicare'
define "Questionnaire URL": 'http://pa-navigator.example/fhir/Questionnaire/home-o2-medicare'
define "Additional Documentation URL": 'http://pa-navigator.example/fhir/Questionnaire/home-o2-additional-documentation'

define "Coverage": First([Coverage])
define "Device Request": First([DeviceRequest])

define "Device Coding":
  if "Device Request" is not null and "Device Request".code is FHIR.CodeableConcept then
    ("Device Request".code as FHIR.CodeableConcept).coding
  else
    {} as List<FHIR.Coding>

define "PAS Context": Criteria."Response" is not null

define "Is Portable Add-on":
  exists ("Device Coding" C where C.code.value = 'E0431')

define "Rule Applies": exists("Device Coding") or "PAS Context"

define "Decision":
  if "Is Portable Add-on" then 'no-pa'
  else if not "PAS Context" then 'crd'
  else Criteria."Decision"

define "Get Summary":
  case "Decision"
    when 'approve' then 'Home oxygen: criteria met (NCD 240.2)'
    when 'deny' then 'Home oxygen: criteria not met (NCD 240.2)'
    when 'pend' then 'Home oxygen: more documentation needed'
    when 'no-pa' then 'Portable oxygen add-on: no prior authorization needed'
    else 'Prior authorization required for home oxygen'
  end

define "Get Detail":
  'HomeOxygenMedicare 1.0.1 decision: ' + "Decision"

define "Coverage Info Extension":
  if "Coverage" is null or "Coverage".id is null then null as FHIR.Extension
  else Ext."Build Coverage Info Extension"(
    CRD."Build Coverage Reference"("Coverage"),
    if "Decision" = 'deny' then 'not-covered' else 'covered',
    Today(),
    CRD."Build Assertion ID"("Assertion Prefix", "Coverage"),
    case "Decision" when 'deny' then null as String when 'no-pa' then 'no-auth' else 'auth-needed' end,
    case "Decision"
      when 'approve' then { 'no-doc' }
      when 'no-pa' then { 'no-doc' }
      when 'deny' then null as List<String>
      else { 'clinical' }
    end,
    if "Decision" in { 'crd', 'pend' } then { 'withpa' } else null as List<String>,
    null as List<String>,
    case "Decision"
      when 'crd' then { "Questionnaire URL" }
      when 'pend' then { "Additional Documentation URL" }
      else null as List<String>
    end,
    null as List<FHIR.CodeableConcept>,
    "Device Coding"
  )
