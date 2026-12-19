# Portfolio data platform: acceptance matrix and release review

Traceability for issue #1586 (program `portfolio-data-platform`, epic #1540).
It maps every acceptance test (AT-01..AT-33), success criterion (SC-001..SC-018),
functional requirement (FR-001..FR-060) and non-functional requirement
(NFR-001..NFR-008) of the local PRD to merged evidence on `portfolio`, and lists
what is still missing.

The PRD is a local, unpublished document. IDs and short titles here are
paraphrased; the PRD remains the authority for wording. Snapshot taken on
2026-12-17 against `origin/portfolio` at `5610a7791` (after PR #1644).

This document does not close #1586. The issue stays open until the owner's
14-day live pilot (#1582) completes and the final reviews below are run.

## 1. How to read this

Status values:

| Status | Meaning |
|---|---|
| covered | Merged synthetic tests exercise the requirement for the v1 scope. |
| partial | Some of it is tested; the "Missing" column says what is not. |
| gap | No merged test or implementation. |
| owner-only | Can only be shown by the owner (live pilot, gates G0-G5). Agents cannot produce it. |

Evidence is cited as `key::test_name`. Each key resolves to a repo-relative
file in the index (section 2). Every cited name was checked to exist as a
`def test_<name>` in that file on `origin/portfolio` (section 9).

"Covered" means covered by synthetic, isolated tests. Tests ending in `_live`
run only against a throwaway MySQL 8.4 when `PDP_DDL_SMOKE_DSN` is set; they are
merged but skipped by default. No test makes a SnapTrade or brokerage call.
Real-account behaviour always needs the owner evidence listed in section 7.

Status summary:

| Kind | Total | covered | partial | gap | owner-only |
|---|---|---|---|---|---|
| Acceptance tests | 33 | 20 | 12 | 0 | 1 |
| Success criteria | 18 | 8 | 6 | 2 | 2 |
| Functional requirements | 60 | 45 | 14 | 0 | 1 |
| Non-functional requirements | 8 | 5 | 3 | 0 | 0 |
| All | 119 | 78 | 35 | 2 | 4 |

## 2. Test file index

Paths under `openbb_platform/tools/portfolio_utils/tests/` unless a full path is given.

| Key | File |
|---|---|
| act | `portfolio_db/test_activity_publisher.py` |
| act_live | `portfolio_db/test_activity_publisher_live.py` |
| adv | `import_wizard/test_advisor_canonical_1573.py` |
| aiex | `deploy/docker/advisor-demo/tests/test_ai_lineage_exclusion.py` |
| aipriv | `test_ai_privacy.py` |
| allow | `snaptrade/test_adapter_allowlist.py` |
| autopub | `portfolio_db/test_auto_publish_policy.py` |
| batches | `import_wizard/test_sync_batches_1571.py` |
| boundary | `snaptrade/test_adapter_import_boundary.py` |
| codec | `portfolio_db/test_read_api_codec.py` |
| cost | `snaptrade/test_cost_guard.py` |
| ctl | `portfolio_db/test_connector_control.py` |
| dbtls | `portfolio_db/test_db_tls_1610.py` |
| deploy | `deploy/docker/tests/test_snaptrade_worker_deploy.py` |
| drill | `portfolio_db/test_rollback_drill_live.py` |
| envelope | `snaptrade/test_envelope_pagination.py` |
| erasure | `portfolio_db/test_erasure.py` |
| erasure_live | `portfolio_db/test_erasure_live.py` |
| exposure | `openbb_platform/extensions/mcp_server/tests/service/test_exposure_policy.py` |
| fence | `portfolio_db/test_publish_fence.py` |
| fence_live | `portfolio_db/test_publish_fence_live.py` |
| fixtures | `snaptrade/test_fixture_conformance.py` |
| isol | `snaptrade/test_isolation.py` |
| life | `portfolio_db/test_connector_lifecycle.py` |
| lineage | `import_wizard/test_advisor_lineage_1624.py` |
| m_core | `portfolio_db/test_migrate_core.py` |
| m_facts | `portfolio_db/test_migrate_facts.py` |
| m_mapping | `portfolio_db/test_migrate_mapping.py` |
| mapping | `portfolio_db/test_mapping.py` |
| mirror | `snaptrade/test_mirror_repository.py` |
| mirror_live | `snaptrade_integration/test_mirror_repository_live.py` |
| mread | `snaptrade/test_mirror_read_api_service.py` |
| mread_live | `portfolio_db/test_mirror_read_api_live.py` |
| metrics | `portfolio_db/test_metrics_exporter_1647.py` |
| n_accounts | `snaptrade_normalize/test_accounts.py` |
| n_act | `snaptrade_normalize/test_normalize_activities.py` |
| n_bal | `snaptrade_normalize/test_balances.py` |
| n_dec | `snaptrade_normalize/test_decimals.py` |
| n_pos | `snaptrade_normalize/test_positions.py` |
| n_wash | `snaptrade_normalize/test_unvested_wash_sale_1652.py` |
| n_award | `snaptrade_normalize/test_award_as_stock_1661.py` |
| n_washfld | `snaptrade_normalize/test_sell_wash_sale_field_1662.py` |
| networth | `import_wizard/test_networth_resolver_1572.py` |
| owner_dec | `portfolio_db/test_owner_decisions.py` |
| owner_dec_live | `portfolio_db/test_owner_decisions_live.py` |
| panel | `import_wizard/test_connector_panel_1566.py` |
| personal | `snaptrade/test_adapter_personal_mode.py` |
| pm | `pm/test_canonical_readers.py` |
| policies | `portfolio_db/test_owner_policies.py` |
| probe | `snaptrade/test_probe_cli.py` |
| probe_g0 | `snaptrade/test_probe_g0_consent.py` |
| probe_g0_live | `portfolio_db/test_probe_g0_consent_live.py` |
| prune | `openbb_platform/providers/fmp_cached/tests/test_prune_brokerage_guard.py` |
| readapi | `portfolio_db/test_read_api_service.py` |
| readapi_live | `portfolio_db/test_read_api_live.py` |
| known | `portfolio_db/test_read_api_as_known_at_1684.py` |
| known_live | `portfolio_db/test_read_api_as_known_at_live_1684.py` |
| known_live3 | `portfolio_db/test_read_api_as_known_at_live_1685.py` |
| sup | `portfolio_db/test_activity_supersession_1607.py` |
| sup_live | `portfolio_db/test_activity_supersession_live_1607.py` |
| readsql | `portfolio_db/test_read_api_sql.py` |
| rec_act | `portfolio_db/test_reconcile_activities.py` |
| rec_pos | `portfolio_db/test_reconcile_positions.py` |
| rec_rules | `portfolio_db/test_reconcile_rules.py` |
| rec_wash | `portfolio_db/test_reconcile_unvested_wash_sale_1652.py` |
| redact | `snaptrade/test_adapter_redaction.py` |
| retention | `snaptrade/test_mirror_retention.py` |
| retry | `snaptrade/test_retry_ratelimit.py` |
| rollback | `portfolio_db/test_pointer_rollback.py` |
| routes1558 | `import_wizard/test_connector_routes_1558.py` |
| sched | `snaptrade/test_scheduler.py` |
| sendcanon | `snaptrade/test_adapter_send_canonical.py` |
| shadow | `snaptrade/test_shadow_sync.py` |
| shadow_live | `snaptrade_integration/test_shadow_sync_live.py` |
| signing | `snaptrade/test_adapter_signing.py` |
| snap | `portfolio_db/test_snapshot_publisher.py` |
| snap_live | `portfolio_db/test_snapshot_publisher_live.py` |
| stc | `openbb_platform/providers/snaptrade_cached/tests/test_snaptrade_cached_fetchers.py` |
| stc_prov | `openbb_platform/providers/snaptrade_cached/tests/test_snaptrade_cached_provider.py` |
| syncsup | `snaptrade/test_mirror_sync_support.py` |
| transport | `snaptrade/test_adapter_transport.py` |
| verify | `portfolio_db/test_rebuild_verifier.py` |
| verify_live | `portfolio_db/test_rebuild_verifier_live.py` |
| widgets | `openbb_platform/extensions/portfolio/tests/test_canonical_widgets_1624.py` |
| worker | `snaptrade/test_connector_worker.py` |

## 3. Acceptance tests (PRD section 18)

| AT | Short title | Requirements | Evidence | Status | Missing |
|---|---|---|---|---|---|
| AT-01 | No/expired/wrong-owner consent blocks fetch, status readable | FR-001, FR-003, FR-041 | ctl::no_consent_blocks_enqueue_and_status_is_readable, ctl::expired_consent_blocks, ctl::consent_of_another_owner_does_not_authorize, routes1558::sync_without_consent_is_blocked_and_status_readable, probe::live_without_g0_consent_is_refused_before_any_call, probe_g0::well_formed_but_unknown_id_is_refused, probe_g0::declined_record_is_refused, probe_g0::expired_record_is_refused, probe_g0::stale_policy_version_is_refused, probe_g0::in_memory_store_is_refused_even_with_a_valid_row, probe_g0::include_orders_is_refused_with_any_approvable_consent, probe_g0_live::g0_check_against_real_consent_rows | covered | |
| AT-02 | Personal key mode only, read-only portal | FR-002, FR-003, FR-004 | personal::credentials_have_no_user_registration_fields, personal::portal_session_always_requests_read_only, personal::portal_body_cannot_widen_scope, signing::personal_mode_sends_no_user_id_or_secret | covered | Owner sees the official login (G0 #1543). |
| AT-03 | Trade/transfer attempts rejected before network on every seam | FR-004, FR-047 | allow::trade_transfer_and_mutations_get_the_trade_category, allow::every_spec_operation_outside_allowlist_is_denied, allow::client_exposes_no_trade_or_transfer_methods, sendcanon::forged_portal_trade_body_is_refused, exposure::execution_actions_are_denied_in_every_profile, exposure::snaptrade_cached_routes_are_denied_for_every_profile | covered | |
| AT-04 | Multi-account, unrelated broker, joint duplicate, colliding last four | FR-005..FR-007, FR-036 | mapping::unrelated_broker_rejected_with_reason, mapping::joint_duplicate_never_auto_merged, mapping::last_four_match_is_weak_and_never_merges, n_accounts::colliding_last_four_not_merged, adv::account_without_an_approved_mapping_is_not_valued | covered | |
| AT-05 | Capability varies per account/resource; empty is not support | FR-008, FR-009, FR-025, FR-050 | probe::matrix_states_counts_and_support, probe::rows_seen_before_a_paging_failure_still_verify_support, readapi::resource_the_account_kind_cannot_have_is_unsupported, readapi::orders_are_unsupported_d6, stc::unsupported_resource_for_account_kind | partial | Real per-account capability record (G1 #1545, AT-27 #1582). Orders and lots deferred (#1583, #1584). |
| AT-06 | Envelopes, pages, shifting offsets, malformed page, retry | FR-009, FR-010, FR-032 | envelope::truncated_page_set_is_incomplete, envelope::missing_page_detected_when_server_skips_ahead, envelope::total_changed_between_pages_is_incomplete, envelope::malformed_bare_list_page_is_incomplete, envelope::transient_error_mid_pagination_is_retried_and_still_complete, mirror::partial_page_set_is_never_complete | covered | |
| AT-07 | Stale 200 from disabled connection, missing timestamp | FR-011, FR-012, FR-016, FR-018, FR-037 | envelope::disabled_connection_200_is_stale_not_fresh, envelope::missing_data_freshness_is_unknown_not_fresh, n_pos::disabled_connection_stale_200_keeps_old_as_of, shadow::disabled_connection_is_unverified_and_never_a_new_generation, panel::unknown_is_not_zero_when_sources_are_missing | covered | |
| AT-08 | Incomplete history, date-only, late events, gaps | FR-013, FR-014, FR-023 | shadow::full_run_completes_and_records_txn_watermark_only_when_history_is_loaded, n_act::date_only_stays_date_only, sched::a_known_gap_on_the_real_sync_never_moves_the_watermark, sched::windows_end_yesterday_and_overlap, syncsup::watermark_never_advances_on_an_incomplete_observation | covered | |
| AT-09 | Decimal strings, nulls, overflow, precision, unknown currency | FR-017, FR-018, FR-020, FR-022 | n_dec::string_parses_to_exact_decimal, n_dec::integer_overflow_rejected, n_dec::zero_null_missing_are_distinct, n_pos::high_precision_units_exact, n_act::missing_currency_is_xxx_never_usd, n_bal::unknown_currency_blocks_net_worth | covered | |
| AT-10 | Same ticker, funds, bonds, options, unsupported fund | FR-019, FR-020 | n_pos::same_ticker_different_instruments_keep_distinct_identity, n_pos::option_contract_terms_and_underlying, n_pos::unsupported_instruments_kept_with_coverage_note, n_pos::cusip_isin_identifiers_kept | covered | |
| AT-11 | Sweep/core, negative margin cash, buying power, two currencies | FR-021, FR-036 | networth::core_sweep_counted_once, networth::buying_power_is_never_counted, networth::negative_cash_is_counted_once, networth::two_currencies_need_a_shown_fx_rate, pm::counted_in_cash_sweep_is_not_double_counted | partial | Owner sweep classification (#1634, owner decision); Fidelity cash semantics confirmed at G1/G2 (#1545, #1563). |
| AT-12 | Signed economic effects for every activity type | FR-023, FR-024 | n_act::buy_signs_preserved_and_fee_not_subtracted_again, n_act::dividend_and_reinvestment_count_once, n_act::transfers_are_not_performance, n_act::split_is_not_a_trade, n_act::option_expiration_no_equity_trade, n_act::reversal_links_structured_target | covered | |
| AT-13 | No fabricated tax facts | FR-022, FR-025, FR-026 | n_pos::cost_basis_aggregate_only_never_a_lot, n_pos::missing_cost_basis_is_missing_not_zero, n_wash::wash_sale_adjustment_is_unknown_labelled_not_publishable, n_wash::loss_sale_stays_plain_sell_without_derived_tax_fact, n_wash::unvested_awards_are_unsupported_and_flagged, n_wash::unvested_awards_do_not_merge_with_the_settled_holding, n_award::award_reported_as_stock_is_labelled_and_held, n_washfld::sell_with_wash_sale_amount_is_noted_and_held, rec_wash::wash_sale_adjustment_held_never_a_fact, rec_wash::snapshot_with_unvested_award_is_held_never_settled, rec_wash::award_reported_as_stock_snapshot_held_never_settled_1661, rec_wash::sell_with_wash_sale_field_held_never_a_fact_1662 | partial | Unknown wash-sale adjustment and unvested stock-plan awards are covered by synthetic fixtures (#1652). Lot ingestion deferred (#1584). An unvested award reported as kind stock is labelled (`unvested_award_suspected`) and held by a description/raw-symbol heuristic (#1661); a SELL carrying a wash-sale field gets the `wash_sale_field_unmodelled` note and flag and is held, the amount is not kept (#1662). Both wire shapes are unconfirmed until the live pilot (AT-27). |
| AT-14 | Ten replays, identical events, CSV/API overlap, ambiguity | FR-027, FR-029, FR-033 | act::replay_ten_times_publishes_once, snap::replay_ten_times_publishes_once, rec_act::replay_ten_times_changes_nothing, rec_act::identical_dividends_with_distinct_ids_stay_two_events, rec_act::two_identical_csv_candidates_hold_api_for_review, n_act::idless_identical_events_use_occurrence | covered | |
| AT-15 | Corrections, same-day and late snapshots, complete empty, failed page | FR-030..FR-032 | act::correction_appends_a_revision_and_moves_the_effective_pointer, sup::header_correction_supersedes_in_one_transaction, sup::persister_reports_header_change_owner_pending_and_writes_nothing, sup_live::live_supersession_is_one_transaction_and_exactly_once, sup_live::live_past_as_known_at_still_shows_the_old_header, snap::same_day_later_snapshot_supersedes, snap::older_snapshot_is_archived_and_never_moves_pointer_back, snap::complete_empty_supersedes_old_holdings, snap::partial_never_replaces_and_writes_nothing | partial | Header corrections (settle date, instrument, class, trade date) supersede the activity with owner approval (#1607, owner decision G2). Partial fills need orders (#1583, deferred). |
| AT-16 | Changed candidate or widened policy invalidates approval | FR-028, FR-033, FR-034 | batches::changed_candidate_refuses_the_approval, batches::widened_batch_invalidates_an_earlier_approval, batches::policy_change_invalidates_an_approval, snap::approval_must_name_this_exact_candidate, autopub::material_correction_pauses_the_scope_and_goes_to_review | partial | Publishers do not yet bind owner approvals to the reviewed batch hash; owner hold not releasable (#1626, in progress). |
| AT-17 | Crash at every commit stage, concurrency: exactly once | FR-027, FR-030, FR-035, FR-048 | act::crash_at_any_stage_leaves_nothing_and_retry_is_exactly_once, snap::crash_at_any_stage_leaves_nothing_and_retry_is_exactly_once, snap::lost_commit_ack_is_rolled_back_and_retry_succeeds, act_live::concurrent_publishers_of_one_batch_publish_once, snap_live::crash_at_each_stage_rolls_back_on_innodb | covered | |
| AT-18 | 429/401/403/timeout/5xx/clock skew: bounded, safe, no secret | FR-015, FR-016, FR-039 | retry::attempts_are_bounded, retry::honors_retry_after_from_fixture_headers, retry::clock_skew_401_is_not_retried, retry::timeouts_are_retried, transport::http_errors_carry_category_only, redact::transport_failure_hides_signed_url_and_cause | covered | |
| AT-19 | Financial canaries never reach a model | FR-038..FR-040, FR-049 | aiex::private_widget_data_never_reaches_the_model, aiex::cached_private_output_in_history_never_reaches_the_model, aiex::last_line_check_refuses_a_private_prompt_before_the_network, aipriv::returns_over_private_snapshots_are_excluded, widgets::manifest_disables_ai_retrieval_for_every_portfolio_widget, adv::ai_context_is_status_and_counts_only | partial | Canary sweep over every derived widget and report is still open in #1575. |
| AT-20 | Raw evidence access, expiry, restore, erasure tombstone | FR-040, FR-044, FR-046 | mread_live::live_reader_role_cannot_read_payloads, mirror_live::payloads_are_ciphertext_at_rest, erasure::restore_reapplies_tombstones_before_jobs_and_never_resurrects, erasure::confirm_erases_only_snaptrade_data_and_records_tombstones, erasure_live::eraser_cannot_delete_csv_rows_and_erasure_keeps_csv_legacy | partial | Expired evidence: no retention-expiry job; retention table D7 not decided (#1542). |
| AT-21 | Pause/disconnect races fetch and commit | FR-042, FR-048 | fence_live::pause_racing_a_pending_commit_waits_then_fences, shadow::pause_while_positions_read_is_in_flight_commits_nothing, shadow::revoke_while_last_transactions_page_is_in_flight_commits_nothing, fence_live::disconnect_fences_publication_and_keeps_history | covered | |
| AT-22 | Reconnect repair, new remote IDs, no silent scope growth | FR-006, FR-007, FR-043 | life::new_remote_id_goes_to_review_and_creates_no_account, life::extra_remote_account_is_review_not_silent_scope_expansion, life::complete_reconnect_continuous_goes_ready_mismatch_goes_review, mapping::confirm_continuity_requires_continuity_item | covered | |
| AT-23 | Disconnect, key revocation, vendor deletion: distinct, truthful | FR-044 | life::lifecycle_text_distinguishes_the_four_outcomes, life::disconnect_never_calls_anything_upstream, life::disconnect_requires_explicit_confirmation | covered | Key revocation and vendor deletion are owner actions (runbook section 5). |
| AT-24 | $0 budget, paid refresh, rate headers, add-ons | FR-015, FR-045 | cost::guard_blocks_every_billable_spec_operation, cost::configuration_cannot_loosen, cost::client_blocks_billable_calls_before_network, ctl::unsupported_or_billable_resources_cannot_be_approved, retry::tracker_guard_vetoes_when_exhausted | covered | |
| AT-25 | Connector off/outage/rollback: CSV, BofA, history unchanged | FR-046..FR-048 | drill::connector_disable_leaves_csv_only_state_intact, fence::non_connector_sources_are_not_fenced, fence::closed_restore_fence_never_blocks_csv_or_manual, fence_live::csv_source_is_not_fenced_by_a_disconnected_connector | partial | Rollback evidence: #1640 (merged via PR #1644). G-5 (#1648) still open: the drill does not exercise balances, BofA flows or the legacy compat tables. |
| AT-26 | Cross-app scope/as-of, keyboard, 20 s pending state, export approval | FR-036, FR-037, FR-041, FR-049 | adv::month_end_buckets_a_late_evening_retrieval_on_its_new_york_day, lineage::approval_refuses_an_unpreviewed_or_changed_lineage, adv::export_preview_and_file_carry_lineage, pm::three_readers_agree_on_totals_and_coverage | partial | Keyboard and 20 s pending covered for the owner console by `openbb_platform/tools/portfolio_utils/tests/import_wizard/test_owner_console_pending_keyboard_1651.py` (#1651); cross-app scope/as-of remains as before. |
| AT-27 | Owner live pilot: account kinds, field meaning, freshness, gaps | FR-008, FR-011, FR-021, FR-022, FR-050 | Owner evidence required: #1582 (pilot), G1 #1545 | owner-only | Masked capability/acceptance record from the owner. |
| AT-28 | Provider blocked, no reader credential: zero SnapTrade calls | FR-051, FR-052, FR-054, FR-058 | stc::miss_is_null_data_not_zero_holdings, stc::stale_generation_is_served_with_warning_never_refreshed, stc::db_outage_is_unavailable_and_retryable, stc::verified_empty_is_an_empty_list_with_evidence, stc_prov::provider_is_db_only_with_no_credentials, boundary::reader_and_provider_packages_do_not_import_the_adapter, readsql::import_boundary_no_adapter_no_fmp_no_network | covered | |
| AT-29 | Fetch all consented resources incl. unknown fields; rebuild typed rows from MySQL | FR-051, FR-053, FR-056, FR-059 | mirror::unknown_fields_are_retained_in_payload, mirror::rebuild_reproduces_typed_rows_from_payloads_only, mirror_live::rebuild_from_payloads_matches_stored_rows, shadow::happy_path_reads_only_mapped_approved_accounts | covered | Covers mirror typed projections; canonical rebuild is SC-017. |
| AT-30 | Three apps, account kinds: identical facts, separate grants | FR-005, FR-036, FR-054, FR-055 | pm::three_readers_agree_on_totals_and_coverage, pm::readers_match_the_read_api_on_totals_and_coverage, readapi_live::live_owner_scoping_hides_other_owner, readapi::unknown_and_other_owners_accounts_are_identical_not_found | partial | Legacy-only accounts have no canonical generation and read as missing (#1625, owner decision). |
| AT-31 | Local labels/grouping/mappings survive resync; no provider writes | FR-033, FR-053, FR-057 | allow::every_spec_operation_outside_allowlist_is_denied, m_core::local_notes_separate_from_provider_fields, m_mapping::refresh_columns_exclude_identity, mapping::rediscovery_is_idempotent, resync_e2e::resync_keeps_local_labels_groupings_and_mappings, resync_e2e::resync_never_writes_local_tables_or_drops, resync_e2e::rediscovery_during_resync_keeps_mapping_decisions, resync_e2e::adapter_sends_only_allowlisted_get_calls, shadow_live::writer_cannot_write_local_label_note_or_grouping_tables, shadow_live::shadow_resync_leaves_local_labels_groupings_and_mappings_unchanged | covered | Offline: `tests/snaptrade/test_resync_preserves_local_state_e2e.py` (SQLite stand-ins, in-memory mapping). The guarantee rests on the live grant test (`test_writer_cannot_write_*`: the sync writer gets 1142/1143 on UPDATE, INSERT and DELETE of the label, note, classification, grouping, source-link, mapping-decision and review-item tables) plus the offline statement-scope test; the live dump test (`test_shadow_resync_leaves_*`) is supporting evidence only, since ShadowSync never connects to `openbb_portfolio`. Live (opt-in, throwaway MySQL 8.4): `tests/snaptrade_integration/test_shadow_sync_live.py` against the real `openbb_portfolio` DDL and grants (#1650). |
| AT-32 | TTL, FMP pruning, storage quota, restore: history kept | FR-040, FR-051, FR-060 | prune::prune_refuses_brokerage_schema_before_any_sql, retention::refuse_brokerage_schema, mirror::repository_has_no_delete_statements, mirror::storage_threshold_pauses_sync_with_explicit_error, erasure::restore_reapplies_tombstones_before_jobs_and_never_resurrects | partial | No test shows a freshness TTL elapsing while data is kept; freshness tests only label status. Archival policy D7 (#1542). |
| AT-33 | As-of / as-known-at around a correction; replay; paging | FR-030, FR-031, FR-054, FR-058, FR-059 | readapi::as_of_reads_the_generation_effective_then, readapi::generation_switch_mid_pagination_is_refused_never_mixed, readapi_live::live_generation_switch_refused_and_as_of_stable, readapi::activity_correction_mid_pagination_is_refused, known::a2_worked_example_every_cut, known::a3_correction_changes_only_cuts_at_or_after_its_first_interval, known_live::live_worked_example_every_cut_through_real_publisher_and_eraser, known_live3::a2_live_business_cut_examples, known_live3::a13_live_walking_a_settled_cut_survives_publishes_between_pages, known_live3::a23_live_number_reuse_after_head_erasure_is_known_from_its_own_start, known_live3::a24_live_pre_1643_erasure_labels_answers_and_refuses_the_gap | partial | As-of reads can return the wrong generation after an erasure restore (#1643). Activity as-of / as-known-at is covered (#1653 design, #1684, #1685). Canonical rebuild from evidence is partial: verify_live::live_published_generations_rebuild_and_match (#1649; limits under SC-017). |

## 4. Success criteria (PRD section 17)

| SC | Short title | Evidence | Status | Missing |
|---|---|---|---|---|
| SC-001 | Each approved account counted once in household total | mapping::joint_duplicate_creates_review_and_resolves_to_one_account, adv::accepted_generations_value_the_account_once, networth::csv_and_api_for_one_account_never_both_count | covered | Owner confirms at G3 (#1576). |
| SC-002 | Ten identical replays add nothing | act::replay_ten_times_publishes_once, snap::replay_ten_times_publishes_once, rec_act::replay_ten_times_changes_nothing | covered | |
| SC-003 | Failed fetch never erases holdings or advances history | shadow::failure_at_any_page_never_advances_the_watermark, snap::partial_never_replaces_and_writes_nothing, shadow::included_account_missing_from_provider_is_unverified_not_zero | covered | |
| SC-004 | Every value has a source and an as-of or explicit unknown | adv::payloads_carry_source_as_of_coverage_and_private_no_model, widgets::every_row_carries_lineage_and_private_no_model, pm::reads_effective_generation_with_full_provenance | partial | Live owner review (G3 #1576). |
| SC-005 | No cash/holding counted twice, incl. core sweep | networth::core_sweep_counted_once, networth::sweep_with_unknown_cash_equivalent_flag_blocks_not_double_counts, pm::brokerage_cash_is_folded_in_exactly_once | partial | Owner comparison (G3); sweep classification #1634. |
| SC-006 | Reviewable within 5 min at 20 accounts / 5,000 positions / 100,000 activities | none | gap | Representative-volume test (listed in #1575). |
| SC-007 | Connection/review pages p95 under 2 s | none | gap | Latency test on the supported host (listed in #1575). |
| SC-008 | Useful pending/error state within 20 s | `openbb_platform/tools/portfolio_utils/tests/import_wizard/test_owner_console_pending_keyboard_1651.py` (pending_state_under_20_seconds, no_answer_times_out_cleanly) | partial | Owner console only (node fake DOM, fake clock; 20 s abort timeout added in #1651); the three behavioural tests need `node` (they fail, not skip, when `CI` or `PDP_REQUIRE_NODE` is set). Other Workspace review/connection widgets have no delayed-response test. |
| SC-009 | Zero trading/transfer requests possible | allow::no_billable_or_trade_operation_is_allowlisted, allow::default_transport_refuses_before_opening_a_socket, exposure::execution_actions_are_denied_in_every_profile, sendcanon::forged_portal_trade_body_is_refused | covered | |
| SC-010 | Zero canaries in logs, telemetry, AI requests | redact::full_run_logs_nothing_sensitive, aiex::private_widget_data_never_reaches_the_model, fixtures::canaries_are_present_and_documented, stc::errors_and_logs_carry_no_financial_values | partial | Canary sweep over every derived consumer is still open in #1575. |
| SC-011 | Pause/disconnect fences every uncommitted batch | fence::stale_epoch_is_fenced, fence_live::pause_fences_stale_and_fresh_batches_then_resume, snap_live::epoch_lock_blocks_a_concurrent_pause_until_commit | covered | |
| SC-012 | 7 daily snapshots before unattended; pilot >= 95% | Owner evidence required: G4 #1581, pilot #1582 | owner-only | Pilot ledger (counts only). |
| SC-013 | Export effort down >= 80% | Owner evidence required: #1582 | owner-only | Owner before/after record. |
| SC-014 | CSV-only and rollback pass regressions with connector off | drill::connector_disable_leaves_csv_only_state_intact, fence_live::csv_source_is_not_fenced_by_a_disconnected_connector, rollback::rollback_never_deletes_or_rewrites_facts | partial | Rollback evidence: #1640 (merged via PR #1644). G-5 (#1648) still open: the drill does not exercise balances, BofA flows or the legacy compat tables. |
| SC-015 | Egress blocked, no reader credential: 100% DB reads | stc::bypass_flags_are_rejected_before_any_read, stc::db_outage_is_unavailable_and_retryable, stc_prov::provider_is_db_only_with_no_credentials, readsql::every_setting_required_and_no_db_fallback | covered | |
| SC-016 | Every consented resource has typed cache, lineage, coverage; no passthrough | m_facts::exact_fact_table_set_in_dependency_order, mread::coverage_newest_first_sentinel_windows_are_null, stc_prov::fetchers_are_not_fmp_base_cached_subclasses, mirror::rebuild_reproduces_typed_rows_from_payloads_only | covered | v1 resources only; orders and lots are explicitly unsupported (#1583, #1584). |
| SC-017 | Rebuild of accepted canonical generation matches | mirror::rebuild_reproduces_typed_rows_from_payloads_only, verify::positions_generation_rebuilds_and_matches_receipt_and_mirror, verify::tampered_mirror_carried_fact_is_a_mismatch_named_by_field, verify::mirror_batch_past_retention_is_evidence_missing, verify::erased_generation_answers_erased_not_a_crash, verify::source_kind_flipped_to_csv_with_recomputed_hashes_never_matches, verify::no_mirror_on_a_snaptrade_generation_is_not_a_plain_match, verify_live::live_published_generations_rebuild_and_match, verify_live::live_erased_generation_answers_erased | partial | Read-only verifier `rebuild_verifier` (#1649, runbook section 4). Limits: (1) only SnapTrade positions and balances are rebuilt from independent evidence (the mirror), and only for the fields the mirror carries; (2) other fields (for example market value) are checked only against the receipt hash, a plain SHA-256 over stored values, so a consistent edit with recomputed hashes passes; (3) CSV and legacy generations get internal-consistency checks only; (4) activities: revision hashes are self-hashes and the batch hash is not rebuildable, so deleting a revision while adjusting `record_counts` passes; (5) typed mirror rows are trusted, not checked against payloads; (6) no production writer yet produces SnapTrade `batch:` source refs or SnapTrade instrument aliases, so on real data positions currently end as `evidence_missing`; (7) deleting the account's `account_source_links` rows together with a `source_kind` flip and a repointed `source_ref` (the same storage-level tampering) returns plain `match`. A skipped required mirror check answers `match_without_mirror` (exit 7), never `match`. |
| SC-018 | Three apps read identical canonical data | pm::three_readers_agree_on_totals_and_coverage, pm::readers_match_the_read_api_on_totals_and_coverage | covered | #1625 for legacy-only accounts. |

## 5. Functional requirements (PRD section 7)

| FR | Short title | Evidence | Status | Missing |
|---|---|---|---|---|
| FR-001 | Disabled until versioned owner consent | ctl::no_consent_blocks_enqueue_and_status_is_readable, ctl::revoked_consent_blocks, probe_g0::stale_policy_version_is_refused, probe_g0::declined_record_is_refused, probe_g0::record_missing_a_read_resource_is_refused, probe_g0_live::g0_check_against_real_consent_rows | covered | Actual consent record: G0 #1543. |
| FR-002 | Owner logs in only in official UI | personal::portal_session_always_requests_read_only, personal::credentials_have_no_user_registration_fields | partial | No test proves OpenBB never collects brokerage credentials; tests show only the read-only portal request and no user-registration fields. The official-login step is owner evidence (G0 #1543). |
| FR-003 | One auth mode; no commercial registration | personal::credentials_have_no_user_registration_fields, signing::personal_mode_sends_no_user_id_or_secret | covered | |
| FR-004 | Read-only; deny trade/transfer everywhere | allow::trade_transfer_and_mutations_get_the_trade_category, sendcanon::forged_method_on_a_legit_path_is_refused, exposure::execution_actions_are_denied_in_every_profile | covered | |
| FR-005 | Distinct IDs; unrelated brokers excluded | mapping::default_allowlist_is_fidelity_only, m_core::remote_ids_only_in_namespaced_alias_tables | covered | |
| FR-006 | Owner-reviewed mappings; no label/last-four merge | mapping::suggestion_has_no_merge_flag, mapping::owner_map_existing_includes_and_records_decision | covered | |
| FR-007 | New accounts excluded; joint duplicates resolve to one | mapping::new_accounts_default_excluded, mapping::joint_duplicate_creates_review_and_resolves_to_one_account | covered | |
| FR-008 | Per-account/resource capability with evidence date | probe::matrix_states_counts_and_support, mread::capabilities_latest_revision_and_binding_scope | partial | Real records: G1 #1545, AT-27 #1582. |
| FR-009 | Cache every supported resource via allowlist | shadow::happy_path_reads_only_mapped_approved_accounts, allow::allowlist_is_exactly_the_reviewed_read_set | covered | Orders/lots deferred (#1583, #1584). |
| FR-010 | Pagination completeness explicit | envelope::truncated_page_set_is_incomplete, envelope::max_pages_bound_reports_incomplete | covered | |
| FR-011 | Separate request/as-of/effective/complete-through times | shadow::clocks_are_separate_and_unknown_stays_unknown, syncsup::complete_transaction_window_records_complete_through | covered | |
| FR-012 | Delayed data never labelled real-time | envelope::unknown_connection_state_is_never_fresh, panel::freshness_thresholds_follow_prd_16 | covered | |
| FR-013 | Requested vs covered periods; no holdings as history | sched::first_run_reads_recent_data_then_full_history_in_chunks, sched::a_gap_stays_while_its_range_is_still_not_refetched | covered | |
| FR-014 | Overlap and reconciliation for late events | sched::then_daily_30_weekly_90_monthly_full, n_act::page_overlap_same_id_same_content_deduped | covered | |
| FR-015 | Single-flight, bounded, backoff, independent of UI | worker::single_flight_skips_while_another_run_holds_the_lock, retry::exponential_backoff_with_jitter_bounded, panel::status_get_never_enqueues_or_changes_policy | covered | |
| FR-016 | Disabled/revoked/unsupported/stale states explicit | envelope::disabled_connection_transactions_are_stale, stc::unsupported_resource_for_account_kind, panel::mirror_outage_shows_unavailable_and_logs_class_only | covered | |
| FR-017 | Exact decimals, no truncation | n_dec::excess_scale_rejected, n_dec::float_rejected, m_facts::no_float_or_double_or_bare_decimal_anywhere | covered | |
| FR-018 | Zero/null/missing/unsupported/stale distinct | codec::vstate_keeps_four_states_distinct, pm::unknown_value_state_is_unknown_not_zero, widgets::unknown_value_is_none_and_its_totals_are_none | covered | |
| FR-019 | Security identity not by ticker | n_pos::identity_uses_kind_and_provider_id, m_core::instrument_symbol_and_cusip_are_not_unique_identity | covered | |
| FR-020 | Unknown instruments retained with coverage note | n_pos::unsupported_instruments_kept_with_coverage_note, networth::unsupported_holding_value_blocks | covered | |
| FR-021 | Cash/sweep/margin under a verified contract | networth::margin_loan_is_subtracted_once, networth::unresolved_sweep_blocks_unattended_publication | partial | Verification of Fidelity semantics (G1 #1545, G2 #1563); sweep classification #1634. |
| FR-022 | Position basis never a lot; per-unit vs total verified | n_pos::cost_basis_aggregate_only_never_a_lot | partial | Per-unit vs total confirmed against broker evidence (G1/G2). |
| FR-023 | Activity ID, type, signs, fees, dates preserved | n_act::unknown_type_staged_never_buy_sell, n_act::sign_conflict_flagged_not_flipped, n_act::buy_signs_preserved_and_fee_not_subtracted_again, n_act::date_only_stays_date_only | covered | |
| FR-024 | Reinvest/transfer/split/option/fee/reversal rules | n_act::dividend_and_reinvestment_count_once, n_act::reversal_is_explicit_and_unlinked_without_structured_target | covered | |
| FR-025 | Open lots only with lot evidence | n_pos::cost_basis_aggregate_only_never_a_lot | covered | v1 publishes no API lots; #1584 deferred. |
| FR-026 | No fabricated tax facts | n_pos::cost_basis_aggregate_only_never_a_lot, n_wash::wash_sale_adjustment_is_unknown_labelled_not_publishable, n_wash::unvested_awards_are_unsupported_and_flagged, n_award::award_reported_as_stock_is_labelled_and_held, n_washfld::sell_with_wash_sale_amount_is_noted_and_held, rec_wash::wash_sale_adjustment_held_never_a_fact, rec_wash::snapshot_with_unvested_award_is_held_never_settled, rec_wash::award_reported_as_stock_snapshot_held_never_settled_1661, rec_wash::sell_with_wash_sale_field_held_never_a_fact_1662 | partial | Wash-sale and stock-plan cases covered (#1652; see AT-13). Verified lot ingestion deferred (#1584). Award-as-stock (#1661) and wash-sale field on a SELL (#1662) are labelled and held; wire shapes unconfirmed until AT-27. |
| FR-027 | Deterministic staged batch with receipt candidate | act::batch_identity_ignores_observed_at_and_row_order, snap::identity_covers_account_resource_asof_adapter_and_content, n_accounts::hash_includes_normalizer_version | covered | |
| FR-028 | Owner approves exact immutable candidate | batches::owner_approves_the_exact_candidate, owner_dec::approve_writes_one_owner_row_per_ref_bound_to_the_reviewed_hash | partial | #1626 (publisher-side hash binding, releasable hold). |
| FR-029 | Idempotent retries; cross-source dedupe | rec_act::exact_match_in_overlap_attaches_api_as_evidence_to_csv_fact, act::replay_ten_times_publishes_once | covered | |
| FR-030 | Atomic generations incl. complete empty | snap::newer_snapshot_supersedes_atomically, pm::two_effective_generations_of_one_account_are_refused | covered | |
| FR-031 | Versioned corrections; one effective record | act::cancellation_retires_the_activity_without_erasing_it, act::header_change_is_refused_not_rewritten, sup::header_correction_supersedes_in_one_transaction, sup::later_corrections_resolve_the_live_head, sup::supersession_on_an_automatic_approval_is_refused, sup::verifier_rebuilds_a_supersession_generation, sup_live::live_headers_stay_immutable_and_the_link_is_append_only, sup_live::live_erasure_takes_the_whole_chain_and_its_link | covered | Header corrections supersede: new activity + retiring revision + `activity_supersessions` in one transaction, owner approval only (#1607). |
| FR-032 | Partial/failed retrieval never zeroes or closes | snap::partial_never_replaces_and_writes_nothing, shadow::included_account_missing_from_provider_is_unverified_not_zero | covered | |
| FR-033 | Effective-dated, owner-approved precedence | rec_rules::cutover_requires_owner_decision_and_cutover_resource, networth::default_precedence_is_csv_before_cutover | covered | |
| FR-034 | Auto-publish opt-in, revocable, scoped | autopub::off_by_default_and_only_exact_one_enables, policies::revoke_ends_the_version_and_bumps_the_epoch | partial | #1645: owner roles can insert deferred auto-policy rows (fails closed; availability only). |
| FR-035 | Publish, receipt, checkpoint as one commit | act::lost_commit_ack_is_rolled_back_and_retry_succeeds, act::checkpoint_as_of_never_moves_backwards | covered | |
| FR-036 | Household/scope/as-of via canonical mappings | adv::account_without_an_approved_mapping_is_not_valued, pm::three_readers_agree_on_totals_and_coverage | partial | #1625 (legacy-only accounts missing from canonical readers). |
| FR-037 | Status UI shows dates/coverage without secrets | panel::status_shows_connection_freshness_and_coverage, panel::review_lists_accounts_excluded_by_default_and_masked | covered | |
| FR-038 | Financial data excluded from AI | aiex::private_widgets_are_never_requested, aipriv::manifest_disables_retrieval_for_private_widgets | covered | D5 field list recorded in #1542. |
| FR-039 | No secrets/values in logs, errors, prompts | redact::full_run_logs_nothing_sensitive, snap::no_financial_values_in_logs_reprs_or_errors | covered | |
| FR-040 | Raw evidence restricted, encrypted, retained per policy | mirror::payload_is_encrypted_and_hmac_addressed, mread_live::live_reader_role_cannot_read_payloads | partial | Retention policy D7 (#1542) and an expiry job. |
| FR-041 | Mutations need owner session + CSRF | routes1558::widget_token_alone_is_rejected, panel::decision_refused_with_a_forged_csrf_token | covered | |
| FR-042 | Pause/disconnect fences and stops calls | life::pause_blocks_enqueue_keeps_data_and_resume_restores, fence_live::disconnect_fences_publication_and_keeps_history | covered | |
| FR-043 | Reconnect repairs with continuity checks | life::same_authorization_and_accounts_is_continuous, life::changed_authorization_with_same_remote_ids_is_review | covered | |
| FR-044 | Distinct deletion/disconnect/revocation actions | erasure::preview_needs_a_local_disconnect_first, life::lifecycle_text_distinguishes_the_four_outcomes | covered | |
| FR-045 | Paid operations disabled | cost::guard_blocks_every_billable_spec_operation, ctl::unsupported_or_billable_resources_cannot_be_approved | covered | Pricing reconfirmed by owner in #1582. |
| FR-046 | CSV and BofA usable without connector | fence::closed_restore_fence_never_blocks_csv_or_manual, drill::connector_disable_leaves_csv_only_state_intact | partial | G-5 (#1648): BofA flows, balances and legacy compat tables in the drill. Rollback evidence is #1640 (merged via PR #1644). |
| FR-047 | Server-side secrets, TLS, no exposure | deploy::worker_secrets_are_secret_files_never_runtime_env, deploy::worker_exposes_no_port_and_is_hardened, transport::tls_context_verifies_certificates_and_hostnames, dbtls::required_is_a_non_empty_ssl_dict_and_fails_closed | covered | |
| FR-048 | Kill switch, bounded queues, safe restart | worker::kill_switch_blocks_before_any_fetch, sched::kill_switch_stops_every_job_kind_before_any_fetch, worker::disabled_by_default | partial | G-3 (#1646): no operator CLI for pause/resume/disconnect (wizard HTTP routes or env kill switch plus restart only). |
| FR-049 | Lineage follows data; exports previewed and approved | adv::export_preview_and_file_carry_lineage, lineage::approval_after_the_data_changed_is_refused | covered | |
| FR-050 | Masked capability/acceptance record for real accounts | Owner evidence required: #1582 (AT-27) | owner-only | |
| FR-051 | All durable in MySQL | readsql::every_setting_required_and_no_db_fallback, mirror_live::atomic_batch_commit_against_real_ddl, snap_live::crash_at_each_stage_rolls_back_on_innodb, act_live::concurrent_publishers_of_one_batch_publish_once | covered | |
| FR-052 | Only the worker calls SnapTrade | stc_prov::worker_only_adapter_is_never_registered_as_a_provider, boundary::scan_covers_reader_extensions_and_deploy_tree | covered | |
| FR-053 | Source mirror separate from canonical facts | shadow::writes_only_mirror_tables, shadow::sync_module_never_imports_canonical_publishers | covered | |
| FR-054 | Versioned local API for every supported read | readapi::hit_returns_envelope_with_exact_decimal_strings, readapi::pages_walk_the_generation_without_gaps_or_repeats, mread::sync_status_summary_and_runs, known::a20_envelope_private_no_model_and_no_rolled_back, known_live3::a11_live_backfilled_chain_reads_like_written_and_backfill_between_pages | partial | Activity as-of / as-known-at covered (#1653, AT-33); orders/lots unsupported until #1583/#1584. |
| FR-055 | Multi-app, multi-kind, owner-scoped | readapi_live::live_owner_scoping_hides_other_owner, pm::readers_match_the_read_api_on_totals_and_coverage | covered | |
| FR-056 | Cache all returned fields in scope only | mirror::unknown_fields_are_retained_in_payload, shadow::resources_not_in_the_job_are_never_fetched | covered | |
| FR-057 | Local edits never written upstream or overwritten | allow::every_spec_operation_outside_allowlist_is_denied, m_mapping::refresh_columns_exclude_identity, resync_e2e::resync_keeps_local_labels_groupings_and_mappings, shadow_live::writer_cannot_write_local_label_note_or_grouping_tables, shadow_live::shadow_resync_leaves_local_labels_groupings_and_mappings_unchanged | covered | Rests on the live grant test (`test_writer_cannot_write_*`) plus the offline statement-scope test; the live dump test is supporting evidence (ShadowSync never connects to `openbb_portfolio`). |
| FR-058 | Completeness by account/resource/window/generation | mread::coverage_newest_first_sentinel_windows_are_null, readapi::empty_date_window_is_not_claimed_verified_empty, panel::coverage_beyond_the_page_cap_is_unknown | covered | |
| FR-059 | Canonical rebuildable; stable historical reads | mirror::rebuild_reproduces_typed_rows_from_payloads_only, verify_live::live_published_generations_rebuild_and_match, readapi_live::live_generation_switch_refused_and_as_of_stable | partial | #1643 as-of after restore. Canonical rebuild is partial (SC-017, #1649): only SnapTrade positions and balances are rebuilt from the mirror, and only for mirror-carried fields; other fields, CSV/legacy generations and activities get receipt-hash or internal-consistency checks only; no production writer yet emits the `batch:` source refs and instrument aliases the mirror rebuild needs. |
| FR-060 | No TTL/prune deletion of brokerage history | prune::prune_refuses_brokerage_schema_before_any_sql, mirror::repository_has_no_delete_statements | covered | Archival policy D7 (#1542). |

## 6. Non-functional requirements (PRD section 17)

| NFR | Short title | Evidence | Status | Missing |
|---|---|---|---|---|
| NFR-001 | Deterministic for same inputs | n_act::order_independent, rec_act::output_is_order_independent, rec_rules::rule_ids_deterministic | covered | |
| NFR-002 | Integrity over availability | snap::partial_never_replaces_and_writes_nothing | covered | |
| NFR-003 | Reads use MySQL only | stc::miss_is_null_data_not_zero_holdings, readsql::import_boundary_no_adapter_no_fmp_no_network | covered | |
| NFR-004 | Bounded retries, queues, storage, retention | retry::policy_rejects_unbounded_settings, envelope::max_pages_must_be_bounded, mirror::storage_threshold_refuses_to_start_a_run | partial | Retention job (D7). Operational status (not a bound) is exported by the G-4 metrics exporter (#1647); queue depth is not (the status call has no job queue). |
| NFR-005 | Reversible without deleting CSV evidence | drill::connector_disable_leaves_csv_only_state_intact, rollback::rollback_never_deletes_or_rewrites_facts | partial | Rollback evidence: #1640 (merged via PR #1644). G-5 (#1648) still open: the drill does not exercise balances, BofA flows or the legacy compat tables. |
| NFR-006 | Synthetic, isolated tests | isol::apply_isolated_env_strips_snaptrade_credentials, isol::mysql_dead_endpoint_cannot_be_reached, fixtures::no_real_looking_identifiers_in_fixtures | covered | |
| NFR-007 | Keyboard-operable, clear status, no color-only meaning | `openbb_platform/tools/portfolio_utils/tests/import_wizard/test_owner_console_pending_keyboard_1651.py` (static contract + rendered controls) | partial | Owner console: native named buttons, labelled inputs, focus-visible, status live region, focus retention after re-render (static + fake-DOM). Not covered: real-browser keyboard run, other Workspace widgets. |
| NFR-008 | No private data in telemetry or model calls | aiex::last_line_still_refuses_classified_context_before_the_question, redact::full_run_logs_nothing_sensitive, metrics::forbidden_label_keys_are_refused, metrics::sensitive_label_values_are_refused_for_every_key, metrics::output_has_only_allowlisted_labels_and_no_canaries, metrics::non_loopback_binds_are_refused | covered | |

## 7. Gates and owner evidence (PRD sections 5 and 20)

Agents cannot pass these. Each needs the owner's recorded decision.

| Gate | Issue | State | Blocks |
|---|---|---|---|
| G0 external data processing consent | #1543 | open | Probe, credential, any live call |
| G1 account/capability pilot (D2 scope, D3 freshness) | #1545 | open | FR-008, FR-021, FR-022, AT-05 |
| G2 accounting and schema contract | #1563 | open | Owner decisions #1607, #1625, #1634; migrations apply |
| Shadow environment and owner shadow run | #1567 | open | G3 |
| G3 readiness pack (reviews, CSV regression, SC-006/SC-007, canary sweep) | #1575 | open | G3 |
| G3 first publish | #1576 | open | SC-001, SC-004, SC-005 owner parts |
| G4 unattended publication (7 daily snapshots) | #1581 | open | SC-012 first half |
| 14-day pilot and live acceptance | #1582 | open | AT-27, FR-050, SC-012, SC-013 |
| G5 production release | #1587 | open (blocked by #1586) | Release |
| Decisions D4-D7, D9 (D8 decided) | #1542 | open | D5 AI allowlist, D7 retention |

## 8. Known gaps and open follow-ups

| Item | Source | Affects | Needs owner? |
|---|---|---|---|
| G-3: no operator CLI for pause/resume/disconnect (#1646) | runbook section 8 | FR-048 | No |
| G-5: rollback drill covers positions and activities only; not balances, BofA flows or legacy compat tables (#1648; rollback evidence #1640) | runbook section 8 | AT-25, SC-014, FR-046, NFR-005 | No |
| #1643: as-of reads after an erasure restore can return the wrong generation | issue | AT-33, FR-054, FR-059 | No |
| #1645: owner roles can insert deferred auto-policy decision rows | issue | FR-034 | No |
| #1626: publishers bind owner approvals to reviewed batch hash; releasable hold | issue (in progress) | AT-16, FR-028 | Partly (hold-release rule) |
| #1607: publication path for header corrections (G2 decided 2026-12-18: supersede, owner approval only; implemented, pending merge) | issue | AT-15, FR-031 | No (decided) |
| #1625: publish `csv_legacy` positions generations | issue, owner decision (G2) | AT-30, FR-036, SC-018 | Yes |
| #1634: owner-approved sweep classification | issue, owner decision (G2) | AT-11, FR-021, SC-005 | Yes |
| #1583: executed-order observations | deferred (D6) | AT-05, AT-15, FR-054 | Yes (separate acceptance) |
| #1584: verified tax-lot ingestion | deferred (D6) | AT-13, FR-025, FR-026 | Yes (separate acceptance) |
| SC-006, SC-007 representative-volume and latency tests | this matrix | SC-006, SC-007 | No (already in #1575) |
| #1651: SC-008, NFR-007, AT-26 pending-state and keyboard tests | issue | SC-008, NFR-007, AT-26 | No |
| #1649: SC-017 canonical rebuild from retained evidence (`rebuild_verifier`; partial, limits under SC-017) | issue | SC-017, FR-059, AT-33 (canonical replay) | No |
| #1650: AT-31 end-to-end resync preserves local edits | issue | AT-31, FR-057 | No |
| #1653: activity as-of / as-known-at reads (implemented by #1684, live acceptance #1685) | issue | AT-33, FR-054 | No |
| Retention-expiry job after D7 | this matrix | AT-20, FR-040, NFR-004 | Yes (D7 first) |

### Filed follow-up issues

| Issue | Scope | Covers |
|---|---|---|
| #1646 | operator CLI for connector pause/resume/disconnect | G-3, FR-048 |
| #1647 | metrics exporter with an enforced label allowlist | G-4, NFR-004, NFR-008 |
| #1648 | rollback drill extension to balances, BofA flows and legacy compat tables | G-5, AT-25, SC-014, FR-046, NFR-005 |
| #1649 | rebuild verifier: canonical generation from retained mirror evidence | SC-017, FR-059, AT-33 |
| #1650 | resync end-to-end keeps local labels, grouping and mappings | AT-31, FR-057 |
| #1651 | pending state within 20 s and keyboard-operable review/consent controls | SC-008, NFR-007, AT-26 |
| #1652 | wash-sale and stock-plan fixtures | AT-13, FR-026 |
| #1653 | activity as-of / as-known-at design | AT-33, FR-054 |

Proposed, not filed: `feat(snaptrade-cache)`: retention-expiry job for source evidence once D7 is decided (AT-20, FR-040, NFR-004). Blocked by #1542.

Items SC-006/SC-007 are already acceptance items of #1575 and need no new issue.

## 9. Verification of cited tests

Every `key::name` above was checked by resolving the key through the index in
section 2 and running, for each citation:

```bash
git grep -q -E "def test_<name>\b" origin/portfolio -- <file>
```

Re-run the check after editing this file or after a rename on `portfolio`.

## 10. Final release review checklist (TODO)

None of these has been run for the release. Run them after the open code
follow-ups land and before G5 (#1587). Record command, exit code and the key
output line on #1586.

Feature diff: the program's PRs #1588..#1644 sit on `portfolio` from
`3c91655c3` (parent of the #1588 merge) to the current head. Use
`git diff 3c91655c3..origin/portfolio` restricted to the program's paths
(`openbb_platform/tools/portfolio_utils`, `openbb_platform/providers/snaptrade_cached`,
`openbb_platform/extensions/{portfolio,mcp_server}`, `deploy/docker`,
`scripts/pdp_rollback_drill.sh`, `docs/operations`, `specs/gh-1540-m1-offline-contract`).

- [ ] Local code review on the feature diff: `local-code-review` skill (`.claude/skills/local-code-review/SKILL.md`), or `/code-review` in Claude Code. Every finding fixed or filed.
- [ ] Local security review on the feature diff: `local-security-review` skill, or `/security-review`. Every finding fixed or filed.
- [ ] Local privacy review on the feature diff: `local-privacy-review` skill. Every finding fixed or filed.
- [ ] Local CI PASS lines: `python scripts/local_ci.py --base 3c91655c3 --merged-with origin/portfolio` (needs PyYAML in the interpreter). Link the log; check each job's PASS line, not just the exit code.
- [ ] Opt-in live suites on a throwaway MySQL 8.4 (never the live host): set `PDP_DDL_SMOKE_DSN` and run the `*_live.py` files listed in section 2 with the isolation variables (temp `HOME`/`USERPROFILE`, dead `DB_*`/`MYSQL_*`).
- [ ] Rollback drill: `scripts/pdp_rollback_drill.sh <python-executable>` (runbook section 6). Record the result; note G-5.
- [ ] Docs gate for this file: `uvx codespell@2.4.1 docs/operations/portfolio-data-platform-acceptance-matrix.md`.
- [ ] Owner evidence attached for every owner-only row (sections 3-5, 7), masked, without account rows or values.
