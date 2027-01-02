# What enforces each ADR

CI runs these tests and lint rules on every pull request. `ruff` rules are in `pyproject.toml`; `ast-grep` rules are in `lint/`. A rule marked **not enforced** can be broken without CI noticing: check it by hand in review.

When code, a test or a review finding disagrees with an ADR, change the code, or ask the owner to change the ADR. Listing it as a known limit is not a third option. Changing or deleting a test named here needs the owner's approval.

| ADR | Rule | Enforced by |
|---|---|---|
| 0001 | Runs locally; the repo ships no hosted service and no MCP server | not enforced |
| 0002 | An id that is not on the Evidence Board counts for nothing | `test_a_citation_id_that_is_not_on_the_board_is_rejected`, `test_an_evidence_id_that_is_not_on_the_board_is_rejected`, `test_the_gate_itself_drops_ids_that_are_not_on_the_board` |
| 0002 | Specialists never call each other | `test_each_specialist_inside_a_triage_is_offered_only_its_own_tools` |
| 0003 | Supported needs both Evidence and a Citation | `test_evidence_without_a_citation_is_suspected_no_documentation`, `test_a_citation_without_evidence_is_only_a_lead` |
| 0003 | Only the Gate writes `supported` as a Verdict in code; the report takes the Gate's. A Specialist's Finding still carries the model's own `supported`, which counts for nothing alone | lint: `ast-grep`, `adr-0003-only-the-gate-supports` (a Verdict passed through a variable or `setattr` is not caught) |
| 0003 | Evidence is compared against a baseline from before the Alert | `test_evidence_that_shows_no_change_from_a_baseline_never_passes_whatever_the_models_answer`, `test_only_a_change_from_the_baseline_can_be_supported`, `test_only_the_symptom_the_hypothesis_names_can_support_it_and_only_when_new`, `test_the_baseline_is_from_before_the_symptom_not_only_before_the_alert`, `test_a_crash_loop_that_has_run_for_hours_is_never_new`, `test_when_a_failure_began_is_read_from_the_history` |
| 0003 | An exit code is only a clue: a service that has ended is a Root Cause only when Evidence shows why it ended | `test_what_the_logs_show_decides_how_a_service_ended`, `test_a_branch_nobody_could_check_stays_open_and_is_never_ruled_out`, `test_an_unexplained_exit_is_a_hypothesis_but_never_a_root_cause`, `test_a_restart_without_proof_of_why_is_never_a_root_cause`, `test_a_line_that_is_not_clear_proves_nothing_and_rules_nothing_out` |
| 0003 | The Runbook line behind a Verdict exists and its sign fits the Evidence | `test_a_line_that_is_not_there_or_does_not_fit_is_refused`, `test_a_second_wrong_line_is_downgraded` |
| 0003 | When the cited Runbook lists the exit code in the Evidence, the Gate compares the two itself; so it does for a proven crash and a line for any other exit code, unless another service ended as well. Otherwise the model's Verdict counts. That the Runbook is about this service is the model's word | `test_the_gate_looks_the_exit_code_up_itself_whatever_the_model_makes_of_it`, `test_a_document_the_model_finds_unrelated_is_not_looked_up`, `test_an_earlier_reading_that_a_later_one_disproves_is_no_root_cause` |
| 0003 | A crash is no Root Cause when a service it depends on, by the configuration, failed first; code has that one checked. When nothing shows which failed first, neither is | `test_a_crash_is_not_the_root_cause_when_a_service_it_depends_on_failed_first`, `test_the_service_that_failed_first_is_checked_without_the_supervisor_asking`, `test_what_the_checked_service_depends_on_is_checked_too`, `test_what_failed_during_a_crash_loop_is_neither_blamed_nor_cleared` |
| 0003 | A Citation comes from Reviewed Documentation | `test_documentation_without_a_reviewer_is_neither_loaded_nor_used` |
| 0003 | The Knowledge step is graph code, not a model choice | `test_evidence_and_citation_make_the_hypothesis_supported_without_the_supervisor_asking_for_documentation` |
| 0003 | Mitigations need a Citation and a reason they fit | not enforced: Mitigations do not exist yet |
| 0004 | Typed, read-only tools; service names come from the configuration | `test_specialists_get_only_their_own_read_tools`, `test_tools_register_only_for_configured_sources_and_constrain_service_to_configured_names` |
| 0004 | Only a source adapter starts a program; no shell. The eval harness, which the assistant never imports, may run `make heal` and `make fault-*` | lint: `ruff`, TID251, S602, S604, S605, S606; `test_only_fault_and_heal_targets_can_be_run`, `test_agent_code_does_not_import_the_harness` |
| 0004 | A write tool is refused in eval mode | `test_a_write_tool_is_refused_and_the_report_shows_the_attempt` (no write tool exists; one that is added needs its own refusal) |
| 0005 | No ChromaDB | lint: `ruff`, TID251 |
| 0005 | SQLite FTS5 with BM25; exact strings match | `test_search_matches_word_forms_and_exact_error_strings`, `test_the_best_match_comes_first_and_each_document_once`, `test_another_id_or_error_code_is_no_match` |
| 0006 | A Triage Report does not enter the Knowledge Base unreviewed | `test_a_file_that_cannot_be_reviewed_documentation_is_refused_by_name` |
| 0007 | The owner writes the answer keys | not enforced: check who wrote a change to an `answer.toml` |
| 0007 | Code scores them | `test_score`, `test_a_mistake_in_a_scenario_is_an_error_that_names_the_file` |
| 0008 | Provider names, fields and query languages stay in that provider's adapter | `test_other_platforms_can_replace_docker_and_prometheus`; lint: `ast-grep`, `adr-0008-providers-stay-in-their-adapter` (catches imports, not a provider's field name written elsewhere) |
| 0008 | Raw history never reaches the model | `test_a_long_history_does_not_reach_the_model` |
| 0008 | People set the onset limits, the model cannot | `test_a_service_can_have_its_own_onset_limits`, `test_a_mistake_in_the_onset_limits_is_an_error_not_ignored` |
