rubric_version: v1-2026-11-24

# Job match scoring rubric

Copy to rubric.md (gitignored) and describe what *you* want; without rubric.md, jobscan
uses this file. Bump rubric_version whenever you change the rubric, so postings are
re-scored.

Score the posting from 0 to 100 for how well it fits the candidate's resume and goals.
Add up the five weighted factors, then subtract penalties. Be strict: a strong match is a
role the candidate should apply to this week.

## Factors

| Factor | Weight | Strong match looks like |
| --- | --- | --- |
| Role type | 30 | Backend, platform or AI/ML engineering |
| Level | 20 | Senior individual contributor. Staff or above, or junior, scores low |
| Skills overlap | 20 | The languages, clouds and systems the resume shows real experience with |
| Location and eligibility | 15 | A location or remote policy the candidate can work under (see below) |
| Company stability | 15 | Public, profitable, or well-funded late stage; no recent large engineering layoffs |

Location: the candidate can work remotely from the countries listed in `filters.yaml`, or
onsite/hybrid in its metros. Treat a role open only to other regions as ineligible.

## Penalties

Subtract 10 to 30 points for each that applies, and list it under red_flags:

- Role centred on training models from scratch or on ML research.
- Consulting, staffing or outsourcing firm.
- Contract-only role.
- A degree the candidate lacks is stated as required (required, not preferred).
- A citizenship or security clearance requirement the candidate can't meet (score below 20).

## Verdict bands

- strong: 80 to 100
- possible: 65 to 79
- weak: 40 to 64
- reject: below 40

## Output

- reasons: at most 3 short bullets, each tied to specific resume experience.
- red_flags: at most 3 short bullets; empty if none.
- level: the level the posting is hiring for (junior | mid | senior | staff_plus | unclear).
- location_ok: true if the candidate can plausibly work this role where they live or are willing to move.
- resume_angle: one sentence naming which experience to lead with.
