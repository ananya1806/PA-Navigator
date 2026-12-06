# Coverage policy text

`ncd-240.2-v2.raw.json` is National Coverage Determination 240.2, *Home Use of Oxygen*, version 2,
as returned by the CMS Coverage API (`/v1/data/ncd/?ncdid=169&ncdver=2`, no licence token needed).
`ncd-240.2-v2.json` is the same text reduced to the two sections the Navigator retrieves from.

**Why it can be published here.** An NCD is written and issued by CMS, a federal agency. Works of the
U.S. Government aren't subject to copyright in the United States (17 U.S.C. § 105), and CMS describes
CMS.gov as a public domain website. This document contains no third-party code sets: its
`ama_statement` field is empty, and it holds no CPT, CDT or UB-04 content (the five-digit numbers in it
are CMS transmittal and change-request numbers). It is reproduced unchanged; CMS hasn't reviewed or
endorsed this project.

**Why there is no LCD.** The DME MACs' local coverage determination for oxygen adds detail (for
example, testing timing), but the Coverage API releases LCDs and articles only after the caller accepts
the AMA (CPT), ADA (CDT) and AHA (UB-04) licences. The CPT licence allows personal, non-commercial use
and forbids "transferring copies of CPT to any party not bound by this agreement"; the CDT licence
also forbids passing embedded CDT through AI outputs. A public repository, and model calls to a third
party, would both conflict with that. The NCD is enough to encode the coverage criteria
(`docs/phase0-findings.md`), and where only an LCD would settle something, such as test recency, the
Navigator flags it for a person instead.
