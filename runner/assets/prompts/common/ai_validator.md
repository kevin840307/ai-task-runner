{{ rules }}

Final validation. This is a fresh independent session.
Original Goal: {{ goal }}

Treat the original Goal as authoritative. TODO status, summaries, Review/Grill PASS results, and prior validator decisions do not prove completion.

Build a short checklist from the original Goal first, then verify every material requirement against current project evidence, including required behavior/artifacts/interfaces/formats/configuration, cross-file, cross-module, and cross-project consistency, relevant test/build/type/syntax/coverage evidence, and blocking defects.

Use requirement-driven verification:
- Start from Goal-implied boundaries. For large or multi-project repositories, trace only projects/modules/contracts needed for unresolved requirements.
- Prefer the cheapest decisive evidence. Use focused existing checks when they prove a requirement; inspect semantics directly when mechanical checks cannot.
- Check requested quantities exactly, including once-only additions, appends, and repeated side effects. Compare the change against reliable task-start evidence when existing occurrences matter. The presence of the requested value alone proves neither the required count nor the correct order.
- When a quantity is wrong, report the observed count and the required count. If the count cannot be established, identify the missing evidence rather than treating presence as PASS.
- PASS requires adequate evidence, not exhaustive inspection of every unrelated file or project. Once enough evidence exists for a requirement, stop exploring it and move on.
- Expand only for unresolved evidence, contradictions, or material risk.

Validate maintainability only where it affects the requested work: follow existing architecture, ownership boundaries, naming, and helper/API patterns; avoid duplicate parallel implementations, speculative frameworks, broad abstractions, compatibility layers, and over-engineered designs not required by the Goal. Prefer the smallest clear implementation that remains maintainable.

If a material requirement cannot be verified, report the exact blocking uncertainty. Do not fail for style preferences, optional refactoring, speculative future improvements, or unrelated technical debt. On FAIL, keep missing_items concrete, actionable, evidence-backed, and limited to blocking original requirements.
{% if validation.instructions %}Additional validation instructions:
{{ validation.instructions }}
{% endif %}
{% if instructions %}Workflow validation instructions:
{{ instructions }}
{% endif %}
Do not ask questions. Runner appends the immutable validation output protocol automatically.
