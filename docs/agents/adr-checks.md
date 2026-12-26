# What enforces each ADR

CI runs these tests and lint rules on every pull request. `ruff` rules are in `pyproject.toml`; `ast-grep` rules are in `lint/`. A rule marked **not enforced** can be broken without CI noticing: check it by hand in review.

When code, a test or a review finding disagrees with an ADR, change the code, or ask the owner to change the ADR. Listing it as a known limit is not a third option. Changing or deleting a test named here needs the owner's approval.

| ADR | Rule | Enforced by |
|---|---|---|
| 0001 | Runs locally; the repo ships no hosted service and no MCP server | not enforced |
| 0002 | An id that is not on the Evidence Board counts for nothing | `test_a_citation_id_that_is_not_on_the_board_is_rejected`, `test_an_evidence_id_that_is_not_on_the_board_is_rejected` |
| 0002 | Specialists never call each other | `test_specialists_get_only_their_own_read_tools` |
| 0003 | Supported needs both Evidence and a Citation | `test_evidence_without_a_citation_is_suspected_no_documentation`, `test_a_citation_without_evidence_is_only_a_lead` |
| 0003 | Only the Gate sets the Verdict supported | lint: `ast-grep`, `adr-0003-only-the-gate-supports` |
| 0003 | Evidence is compared against a baseline from before the Alert | `test_evidence_that_shows_no_change_from_a_baseline_never_passes_whatever_the_models_answer`, `test_only_a_change_from_the_baseline_can_be_supported` |
| 0003 | The Knowledge step is graph code, not a model choice | `test_evidence_and_citation_make_the_hypothesis_supported_without_the_supervisor_asking_for_documentation` |
| 0003 | Mitigations need a Citation and a reason they fit | not enforced: Mitigations do not exist yet |
| 0004 | Typed, read-only tools; service names come from the configuration | `test_specialists_get_only_their_own_read_tools`, `test_tools_register_only_for_configured_sources_and_constrain_service_to_configured_names` |
| 0004 | Only a source adapter starts a program; no shell | lint: `ruff`, TID251 |
| 0005 | No ChromaDB | lint: `ruff`, TID251 |
| 0005 | SQLite FTS5 with BM25; exact strings match | `test_search_matches_word_forms_and_exact_error_strings` |
| 0006 | A Triage Report does not enter the Knowledge Base unreviewed | `test_a_file_that_cannot_be_reviewed_documentation_is_refused_by_name` |
| 0007 | The owner writes the answer keys; code scores them | not enforced: no Scenarios exist yet |
