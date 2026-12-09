## Summary
<!-- What does this PR change, and why? -->

## Review tier
<!--
Tick EXACTLY ONE tier and apply the matching label (tier-0, tier-1 or tier-2).
If the PR fits more than one tier, the highest applies. When in doubt, choose the higher tier.
The first reviewer confirms the tier by approving, and may raise it (change the label) but not lower it.
-->
- [ ] Tier 0 (Trivial, 1 approval): typos, documentation, linting, renaming, one-line hotfixes. In hardware driver code: only comment-only or docstring-only changes.
- [ ] Tier 1 (Contained, 1 approval): an isolated feature outside the hardware drivers (e.g. a GUI button), a small abstraction, or improved exception handling outside the hardware drivers.
- [ ] Tier 2 (High impact, 2 approvals): novel concepts; safety-related changes (e.g. stage movement, interlocks); changes to abstract or base classes (e.g. HwComponent); new drivers; any other change to existing hardware driver code, whatever its size.

If this is Tier 0 and touches driver or base-class files:
- [ ] Comment/docstring-only: the driver and base-class changes in this PR are comments or docstrings only.

## CE / CRA impact
<!--
Tick EXACTLY ONE box (Yes or No) per question. Merging is blocked until all three are answered.
Any "Yes" also blocks merging until a ce reviewer approves the PR.
-->

**Hardware & safety**: changes motion, homing, interlocks, power/beam/light-source limits,
timeouts or error handling in instrument control, or limit/config values?
- [ ] CE-HW: Yes
- [ ] CE-HW: No

**Security**: changes auth/permissions, encryption, network ports/protocols/remote access,
the update/patch mechanism, or adds/updates a third-party dependency?
- [ ] CE-SEC: Yes
- [ ] CE-SEC: No

**Technical File / Intended Use**: changes behaviour of a documented feature, defaults,
supported configurations, warnings, or user-facing documentation?
- [ ] CE-TF: Yes
- [ ] CE-TF: No

**Verification**: tested on:
- [ ] Real instrument (which one?):
- [ ] Simulator
- [ ] Not yet (add label `needs-hw-verification`)
- [ ] N/A: no change to code that runs on or controls an instrument (e.g. docs, CI, tests only)

**Justification**:
