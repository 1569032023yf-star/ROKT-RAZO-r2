-- Schema only, no rows. / 只读结构，无数据行。
CREATE INDEX idx_auth_entries_auth ON send_authorization_entries(authorization_id);

CREATE INDEX idx_auth_entries_status ON send_authorization_entries(authorization_id, status);

CREATE INDEX idx_bounce_email ON bounce_log(email);

CREATE INDEX idx_discovery_city_status ON lead_discovery_results(active_city_id, validation_status);

CREATE INDEX idx_discovery_identity ON lead_discovery_results(normalized_business_name, normalized_address, city, state);

CREATE UNIQUE INDEX idx_discovery_provider_result ON lead_discovery_results(provider, provider_result_id) WHERE provider_result_id IS NOT NULL AND provider_result_id != '';

CREATE INDEX idx_discovery_query_state ON lead_discovery_query_state(active_city_id, provider, status);

CREATE INDEX idx_fb_q_lead ON fb_enrichment_queue(lead_id);

CREATE INDEX idx_fb_q_status ON fb_enrichment_queue(fb_check_status);

CREATE INDEX idx_job_runs_date ON job_runs(business_date);

CREATE INDEX idx_job_runs_stage ON job_runs(stage, business_date);

CREATE INDEX idx_leads_domain ON leads(domain_hash);

CREATE INDEX idx_leads_domain_v2 ON "leads"(domain_hash);

CREATE INDEX idx_leads_email ON leads(email);

CREATE INDEX idx_leads_email_v2 ON "leads"(email);

CREATE INDEX idx_leads_location_key ON leads(location_key);

CREATE INDEX idx_leads_organization_key ON leads(organization_key);

CREATE INDEX idx_leads_review_status ON leads(review_status, next_review_at);

CREATE INDEX idx_leads_score ON leads(confidence_score);

CREATE INDEX idx_leads_score_v2 ON "leads"(confidence_score);

CREATE INDEX idx_leads_status ON leads(status);

CREATE INDEX idx_leads_status_v2 ON "leads"(status);

CREATE INDEX idx_manual_email_lead_time ON manual_email_submission(lead_id, submitted_at);

CREATE INDEX idx_manual_send_queue_status ON manual_send_queue(status);

CREATE INDEX idx_rem_status ON remediation_candidates(remediation_status);

CREATE UNIQUE INDEX idx_retail_city_only_one_active ON retail_city_queue(status) WHERE status='active';

CREATE INDEX idx_review_log_lead_time ON review_log(lead_id, reviewed_at);

CREATE INDEX idx_send_auth_plan ON send_authorizations(plan_id)
;

CREATE INDEX idx_send_auth_status ON send_authorizations(status)
;

CREATE INDEX idx_send_log_batch_type ON send_log(outreach_batch_date, message_type, status);

CREATE INDEX idx_send_log_lead ON send_log(lead_id);

CREATE UNIQUE INDEX idx_send_log_sent_plan_entry ON send_log(plan_entry_id) WHERE status='sent' AND plan_entry_id IS NOT NULL;

CREATE INDEX idx_suppression_email ON suppression_list(email);

CREATE INDEX idx_tracking_msg_id ON email_tracking_messages(tracking_message_id);

CREATE TABLE bounce_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER,
    email TEXT,
    domain TEXT,
    campaign TEXT,
    bounce_received_at TEXT,
    status_code TEXT,
    diagnostic_code TEXT,
    bounce_type TEXT,
    raw_message_subject TEXT,
    recommended_action TEXT,
    processed_at TEXT
);

CREATE TABLE city_discovery_reports (
                id INTEGER PRIMARY KEY,
                active_city_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                totals_json TEXT,
                generated_at TEXT NOT NULL
            );

CREATE TABLE contact_recovery (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER,
    org_name TEXT,
    email TEXT,
    domain TEXT,
    reason TEXT,
    status TEXT DEFAULT 'pending',
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE email_tracking_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, tracking_message_id TEXT UNIQUE, plan_entry_id TEXT, lead_id INTEGER, organization_key TEXT, send_log_id INTEGER, smtp_message_id TEXT, token_hash TEXT, status TEXT DEFAULT "prepared", tracking_base_url TEXT, created_at TEXT, activated_at TEXT, disabled_at TEXT, is_test INTEGER DEFAULT 0);

CREATE TABLE fb_enrichment_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id INTEGER UNIQUE NOT NULL,
        store_name TEXT,
        city TEXT,
        state TEXT,
        official_website TEXT,
        review_reason_code TEXT,
        facebook_url TEXT,
        facebook_source TEXT,
        fb_check_status TEXT DEFAULT 'pending',
        fb_last_checked_at TIMESTAMP,
        fb_retry_count INTEGER DEFAULT 0,
        fb_match_score REAL DEFAULT 0,
        fb_email TEXT,
        fb_evidence_url TEXT,
        fb_evidence_snippet TEXT,
        fb_exclusion_reason TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

CREATE TABLE final_send_plan (
                id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL, lead_id INTEGER NOT NULL, recipient_email TEXT NOT NULL,
                company_name TEXT NOT NULL, customer_type TEXT, lead_segment TEXT, template_id TEXT,
                source_city TEXT, source_state TEXT, evidence_url TEXT NOT NULL, hygiene_passed_at TEXT NOT NULL,
                message_type TEXT NOT NULL CHECK(message_type IN ('new_outreach','follow_up')),
                outreach_batch_date TEXT NOT NULL, planned_sequence INTEGER NOT NULL, subject TEXT NOT NULL,
                body_text TEXT NOT NULL, body_html TEXT, status TEXT NOT NULL DEFAULT 'planned',
                skip_reason TEXT, sent_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, template_key TEXT, content_sha256 TEXT, renderer_version TEXT, renderer_sha256 TEXT, rendered_subject TEXT, rendered_text_body TEXT, rendered_html_body TEXT,
                UNIQUE(plan_id, planned_sequence), UNIQUE(plan_id, lead_id));

CREATE TABLE job_runs (
        run_id TEXT PRIMARY KEY,
        stage TEXT NOT NULL,
        business_date TEXT NOT NULL,
        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        finished_at TIMESTAMP,
        status TEXT DEFAULT 'running',
        target INTEGER DEFAULT 0,
        actual INTEGER DEFAULT 0,
        gap INTEGER DEFAULT 0,
        current_step TEXT,
        stop_reason TEXT,
        error TEXT,
        process_id INTEGER,
        dry_run INTEGER DEFAULT 1
    );

CREATE TABLE lead_discovery_hits (
                id INTEGER PRIMARY KEY,
                discovery_result_id INTEGER NOT NULL,
                query_family TEXT NOT NULL,
                source_query TEXT,
                provider TEXT NOT NULL,
                provider_result_id TEXT,
                seen_at TEXT NOT NULL,
                UNIQUE(discovery_result_id, query_family, provider, provider_result_id)
            );

CREATE TABLE lead_discovery_query_state (
                id INTEGER PRIMARY KEY,
                active_city_id INTEGER NOT NULL,
                provider TEXT NOT NULL,
                query_family TEXT NOT NULL,
                query_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                page_cursor TEXT DEFAULT '',
                pages_processed INTEGER NOT NULL DEFAULT 0,
                results_seen INTEGER NOT NULL DEFAULT 0,
                new_unique_places INTEGER NOT NULL DEFAULT 0,
                duplicate_places INTEGER NOT NULL DEFAULT 0,
                provider_errors INTEGER NOT NULL DEFAULT 0,
                consecutive_pages_without_new_place INTEGER NOT NULL DEFAULT 0,
                last_success_at TEXT,
                last_error TEXT,
                resume_state TEXT,
                started_at TEXT,
                completed_at TEXT,
                UNIQUE(active_city_id, provider, query_family)
            );

CREATE TABLE lead_discovery_results (
                id INTEGER PRIMARY KEY,
                provider TEXT NOT NULL,
                provider_result_id TEXT,
                place_id TEXT,
                business_name TEXT NOT NULL,
                normalized_business_name TEXT,
                formatted_address TEXT,
                normalized_address TEXT,
                city TEXT,
                state TEXT,
                postal_code TEXT,
                phone TEXT,
                normalized_phone TEXT,
                website TEXT,
                normalized_domain TEXT,
                business_status TEXT,
                primary_type TEXT,
                raw_types_json TEXT,
                source_query TEXT,
                query_family TEXT,
                source_url TEXT,
                raw_payload_json TEXT,
                active_city_id INTEGER NOT NULL,
                discovered_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                validation_status TEXT NOT NULL DEFAULT 'validation_pending',
                history_crosscheck_result TEXT,
                linked_lead_id INTEGER,
                rejection_reason TEXT,
                country TEXT,
                evidence_url TEXT,
                evidence_snippet TEXT,
                evidence_method TEXT,
                contact_form_url TEXT,
                official_match INTEGER DEFAULT 0,
                location_status TEXT,
                created_lead_via TEXT DEFAULT 'bd_db.insert_lead'
            );

CREATE TABLE lead_email_history (
                id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL, email TEXT, email_status TEXT NOT NULL,
                role TEXT, evidence_url TEXT, evidence_snippet TEXT, evidence_method TEXT,
                replaced_at TEXT NOT NULL, replaced_by TEXT, replacement_reason TEXT
            );

CREATE TABLE "leads" (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_name TEXT NOT NULL, store_type TEXT, city TEXT, state TEXT,
    official_website TEXT, contact_page TEXT, wholesale_or_vendor_page TEXT,
    email TEXT, email_type TEXT, contact_form_url TEXT,
    evidence_url TEXT, source_keyword TEXT, fit_reason TEXT, product_fit TEXT,
    confidence_score TEXT, status TEXT DEFAULT 'new',
    email_subject TEXT, email_body TEXT,
    collected_at TIMESTAMP, last_checked_at TIMESTAMP,
    sent_at TIMESTAMP, replied_at TIMESTAMP, bounced_at TIMESTAMP,
    unsubscribed_at TIMESTAMP, last_followup_at TIMESTAMP,
    followup_count INTEGER DEFAULT 0, notes TEXT, error_message TEXT,
    domain_hash TEXT, email_source_type TEXT DEFAULT 'unknown',
    email_verified_on_official_site INTEGER DEFAULT 0,
    mx_provider TEXT DEFAULT '', campaign TEXT DEFAULT '',
    template_id TEXT DEFAULT '', priority TEXT DEFAULT 'normal',
    manual_found_email TEXT, manual_email_source_url TEXT,
    manual_email_source_type TEXT, manual_decision TEXT, manual_note TEXT,
    manual_verified_by TEXT DEFAULT 'user', manual_verified_at TIMESTAMP,
    evidence_snippet TEXT, evidence_checked_at TEXT, evidence_method TEXT,
    lead_identity_hash TEXT UNIQUE,
    source_platform TEXT DEFAULT ''
, review_reason_code TEXT, review_reason_detail TEXT, review_status TEXT DEFAULT 'pending', review_priority TEXT DEFAULT 'normal', review_created_at TIMESTAMP, review_updated_at TIMESTAMP, formatted_address TEXT, normalized_address TEXT, phone TEXT, normalized_phone TEXT, auto_sendable INTEGER NOT NULL DEFAULT 0, manual_sendable INTEGER NOT NULL DEFAULT 0, defer_reason TEXT, next_review_at TEXT, recheck_pending TEXT, primary_outreach_email TEXT, organization_key TEXT DEFAULT '', location_key TEXT DEFAULT '', contact_channel TEXT DEFAULT '', history_status TEXT DEFAULT '', send_eligibility TEXT DEFAULT '', organization_first_outreach_sent_at TEXT DEFAULT '', organization_first_outreach_lead_id INTEGER DEFAULT 0, tracking_message_id TEXT DEFAULT "", tracking_token_hash TEXT DEFAULT "", email_sendable INTEGER DEFAULT 1, follow_up_eligible INTEGER DEFAULT 1, contact_recovery_required INTEGER DEFAULT 0, delivery_policy_review INTEGER DEFAULT 0, deferred_until TEXT, recipient_timezone TEXT, timezone_status TEXT DEFAULT 'UNSET', sendable_for_automatic_schedule INTEGER DEFAULT 1, icp_route TEXT, icp_priority TEXT, icp_reason TEXT, icp_classified_at TEXT, icp_version TEXT);

CREATE TABLE manual_email_submission (
                id TEXT PRIMARY KEY, lead_id INTEGER NOT NULL, previous_email TEXT, submitted_email TEXT NOT NULL,
                submitted_by TEXT NOT NULL, submitted_at TEXT NOT NULL, evidence_url TEXT, evidence_snippet TEXT,
                evidence_method TEXT, contact_role TEXT, notes TEXT, history_match_result TEXT, hygiene_result TEXT,
                final_status TEXT NOT NULL, failure_reason TEXT, promoted_to_a0_at TEXT
            );

CREATE TABLE manual_send_queue (
                id INTEGER PRIMARY KEY, lead_id INTEGER NOT NULL UNIQUE, status TEXT NOT NULL,
                approved_at TEXT NOT NULL, reviewer TEXT NOT NULL, reason TEXT, consumed_at TEXT,
                action_id TEXT
            );

CREATE TABLE provider_request_audit (
                id INTEGER PRIMARY KEY,
                active_city_id INTEGER NOT NULL,
                provider TEXT NOT NULL,
                query_family TEXT,
                source_query TEXT,
                page_cursor TEXT,
                next_page_cursor TEXT,
                status TEXT NOT NULL,
                error TEXT,
                result_count INTEGER NOT NULL DEFAULT 0,
                request_count INTEGER NOT NULL DEFAULT 0,
                cost_units INTEGER NOT NULL DEFAULT 0,
                requested_at TEXT NOT NULL
            );

CREATE TABLE remediation_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    send_log_id INTEGER NOT NULL,
    lead_id INTEGER NOT NULL,
    store_name TEXT,
    organization_key TEXT,
    recipient_email TEXT,
    original_subject TEXT,
    state TEXT, city TEXT, store_type TEXT,
    original_sent_at TEXT,
    remediation_status TEXT DEFAULT 'pending_check',
    reply_status TEXT, bounce_status TEXT,
    unsubscribe_status TEXT, suppression_status TEXT,
    correct_template_key TEXT,
    rendered_subject TEXT,
    rendered_text_preview TEXT,
    rendered_html_preview TEXT,
    routing_reason TEXT,
    template_sha256 TEXT,
    approval_status TEXT DEFAULT 'pending',
    notes TEXT,
    created_at TEXT, updated_at TEXT
);

CREATE TABLE reply_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER,
    email TEXT,
    reply_received_at TEXT,
    reply_type TEXT,
    summary TEXT,
    suggested_action TEXT,
    raw_subject TEXT,
    processed_at TEXT
);

CREATE TABLE retail_city_queue (
                id INTEGER PRIMARY KEY, city TEXT NOT NULL, state TEXT NOT NULL, priority INTEGER NOT NULL,
                timezone TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', started_at TEXT, completed_at TEXT,
                active_query_family TEXT, active_source TEXT, page_cursor TEXT, discovered_count INTEGER NOT NULL DEFAULT 0,
                unique_domain_count INTEGER NOT NULL DEFAULT 0, official_site_count INTEGER NOT NULL DEFAULT 0,
                public_email_count INTEGER NOT NULL DEFAULT 0, strict_a0_count INTEGER NOT NULL DEFAULT 0,
                manual_review_count INTEGER NOT NULL DEFAULT 0, contact_form_count INTEGER NOT NULL DEFAULT 0,
                duplicate_count INTEGER NOT NULL DEFAULT 0, rejected_count INTEGER NOT NULL DEFAULT 0,
                last_new_domain_at TEXT, completion_reason TEXT, active_provider TEXT, pages_processed INTEGER NOT NULL DEFAULT 0, results_seen INTEGER NOT NULL DEFAULT 0, new_unique_places INTEGER NOT NULL DEFAULT 0, duplicate_places INTEGER NOT NULL DEFAULT 0, provider_errors INTEGER NOT NULL DEFAULT 0, consecutive_pages_without_new_place INTEGER NOT NULL DEFAULT 0, last_success_at TEXT, last_error TEXT, resume_state TEXT, web_directory_status TEXT, UNIQUE(city, state));

CREATE TABLE review_log (
        action_id TEXT PRIMARY KEY,
        lead_id INTEGER,
        previous_status TEXT,
        new_status TEXT,
        decision TEXT,
        reviewer TEXT,
        reason_code TEXT,
        reason_detail TEXT,
        reviewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        hygiene_result TEXT,
        request_id TEXT
    , evidence_url TEXT, source_channel TEXT, whether_auto_sendable INTEGER NOT NULL DEFAULT 0, whether_manual_sendable INTEGER NOT NULL DEFAULT 0);

CREATE TABLE send_authorization_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    authorization_id TEXT NOT NULL,
    plan_entry_id INTEGER NOT NULL,
    lead_id INTEGER NOT NULL,
    recipient_email TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    consumed_at TEXT,
    status TEXT DEFAULT 'pending',
    UNIQUE(authorization_id, plan_entry_id)
);

CREATE TABLE send_authorizations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        authorization_id TEXT NOT NULL UNIQUE,
        plan_id TEXT NOT NULL,
        outreach_batch_date TEXT NOT NULL,
        plan_entries_hash TEXT NOT NULL,
        approved_entry_count INTEGER NOT NULL,
        database_sha256 TEXT,
        preflight_status TEXT NOT NULL DEFAULT 'pending',
        approved_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        approved_by TEXT NOT NULL DEFAULT 'system',
        consumed_at TEXT,
        status TEXT NOT NULL DEFAULT 'approved',
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    );

CREATE TABLE send_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lead_id INTEGER,
        email TEXT,
        subject TEXT,
        status TEXT,
        error_message TEXT,
        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, message_id TEXT, template_id TEXT, customer_type TEXT, routing_reason TEXT, batch_id TEXT, source_platform TEXT, message_type TEXT, outreach_batch_date TEXT, plan_entry_id INTEGER, tracking_token_hash TEXT, recipient_timezone TEXT, scheduled_local_time TEXT, scheduled_utc_time TEXT, actual_sent_at_local TEXT, local_time_deviation_seconds INTEGER, smtp_accepted_at TEXT, authorization_id TEXT,
        FOREIGN KEY (lead_id) REFERENCES leads(id)
    );

CREATE TABLE suppression_list (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE,
        reason TEXT,
        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

CREATE TABLE system_config (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT
);

CREATE TABLE system_state (
        key TEXT PRIMARY KEY,
        value TEXT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );

CREATE TABLE unmatched_dsn (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_message_id TEXT,
    final_recipient TEXT,
    original_recipient TEXT,
    x_failed_recipients TEXT,
    diagnostic_code TEXT,
    status_code TEXT,
    original_message_id TEXT,
    original_subject TEXT,
    original_sent_at TEXT,
    detected_at TEXT,
    processed_at TEXT,
    matched_send_log_id INTEGER,
    notes TEXT
);
