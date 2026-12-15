<skills_system priority="1">

## Available Skills

<!-- SKILLS_TABLE_START -->
<usage>
When users ask you to perform tasks, check if any of the available skills below can help complete the task more effectively. Skills provide specialized capabilities and domain knowledge.

How to use skills:
- Read the skill file at `.agents/skills/<skill-name>/SKILL.md`
- Base directory provided in output for resolving bundled resources (references/, scripts/, assets/)

Usage notes:
- For test planning, execution, chaos and reporting tasks, prefer the cv-test-* skills listed in <available_skills> below
- Do not invent or invoke project skills that are not listed in <available_skills>
- Do not invoke a skill that is already loaded in your context
- Each skill invocation is stateless
- Canonical project skill location: `.agents/skills/` (symlinked from `.cursor/skills`, `.claude/skills`, `.github/skills`)
- Only `cv-*` skills are versioned in this repository
- Plans, runs and reports must stay on the fork `szbr00/cvtest`; never push to upstream CurvineIO and never upload reports or run artifacts anywhere except through `tools/publish_public_report.py`
- Public reports are English-only, results-only and strictly sanitized; when in doubt, do not publish
</usage>

<available_skills>

<skill>
<name>cv-test-chaos</name>
<description>Inject faults into a running cvdeploy instance on the agent's own judgement instead of running fixed scenarios. Use when the user asks for chaos testing, fault injection, resilience probing, or wants an agent to decide when and what to break while a suite runs.</description>
<location>project</location>
</skill>

<skill>
<name>cv-test-plan</name>
<description>Build or validate a deterministic cvtest lane plan (plan.json) bound to one curvine commit, selecting modules and suites from the repository registry. Use when the user asks what to run, wants a nightly/one-off test plan, needs to add a module or suite to a lane, or wants to inspect why a plan is invalid.</description>
<location>project</location>
</skill>

<skill>
<name>cv-test-report</name>
<description>Turn cvtest lane evidence into one sanitized, English-only public report and dispatch it to the test-reports site through the repository_dispatch tools. Use when the user asks to publish test results, prepare a nightly report, validate a report draft, or withdraw a mistaken report.</description>
<location>project</location>
</skill>

<skill>
<name>cv-test-run</name>
<description>Execute a validated cvtest lane plan locally in containerized jobs, wave by wave, and collect per-job run.json plus a lane.json rollup. Use when the user asks to run a lane, re-run a night/module, dry-run a plan, or investigate why a container job failed or timed out.</description>
<location>project</location>
</skill>

</available_skills>
<!-- SKILLS_TABLE_END -->

</skills_system>
