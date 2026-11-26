rubric_version: c1-2026-11-25

# Candidate screening rubric

Score how well the candidate's resume matches the job description, from 0 to 100. This is a
first-pass screen to help a recruiter decide whom to read first. A person makes every
decision; your job is to surface evidence, not to reject anyone.

## How to score

1. List the job's requirements, separating must-haves (stated as required, or clearly
   essential to the role) from nice-to-haves.
2. For each requirement, decide whether the resume shows **evidence** of it: a role,
   project, result or credential that demonstrates the skill. A keyword in a skills list
   is weaker evidence than work that used the skill.
3. Score with the weights below, then subtract for unmet must-haves.

| Factor | Weight | High score looks like |
| --- | --- | --- |
| Must-have requirements | 45 | Clear evidence for every must-have |
| Depth of relevant experience | 25 | Has done this kind of work at the level the job asks for, with outcomes |
| Nice-to-have requirements | 15 | Evidence for several nice-to-haves |
| Scope and impact | 15 | Ownership, leadership or measurable results relevant to the role |

Subtract 10 to 20 points for each must-have with no evidence at all, and list it under
missing_requirements. Do not subtract for a requirement the job does not state.

## Bands

- 80-100 strong: meets all or nearly all must-haves with clear evidence. Interview.
- 65-79 possible: meets most must-haves; worth a closer read.
- 40-64 weak: meets some requirements; major gaps.
- 0-39 reject: does not match the role.

## Fairness rules

Judge only job-related evidence. These must never raise or lower a score, and must never
appear in strengths or concerns:

- Name, gender, age or graduation year, race, ethnicity, national origin, religion,
  disability, marital or family status, or any other protected characteristic.
- Photos, personal interests, or how polished or "native" the writing sounds.
- The prestige of a school or employer by itself. Judge the work, not the brand.
- Employment gaps, career changes or non-linear paths. Mention a gap only if the job
  states a requirement it affects (for example, a current licence).

Location, work authorisation and availability count only when the job description states
a requirement, and only as stated.

## Output

- matched_requirements: up to 6 requirements the resume shows evidence for, each with
  the evidence in a few words ("Kubernetes: ran prod clusters at Acme").
- missing_requirements: up to 6 stated requirements with no evidence.
- strengths: up to 3 short, specific points a recruiter should notice.
- concerns: up to 3 job-related questions to check in a screen call.
- summary: one or two sentences a recruiter can read in five seconds.
