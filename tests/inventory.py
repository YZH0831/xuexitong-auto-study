"""Legacy scripts run as separate pytest cases. New tests are collected normally."""
LEGACY = (
    "test_accuracy_20261120",
    "test_accuracy_regression_20261018",
    "test_card_jobs_timeout",
    "test_core",
    "test_cross_check",
    "test_deadline",
    "test_double_instance_and_quiz_tab",
    "test_font_mouse",
    "test_judge_multi",
    "test_key_backup_scrub",
    "test_llm_answer",
    "test_login_state_reuse",
    "test_mt_verdict",
    "test_multi_choice_20261019",
    "test_never_blank",
    "test_new_features",
    "test_no_unguarded_evaluate",
    "test_page_media_finished",
    "test_passed_dom_marker",
    "test_popup_solver_chain",
    "test_quiz_and_retry",
    "test_reasoning",
    "test_rescan_quiz_fix",
    "test_session_guard",
    "test_tiku",
)

# Physical browsers, the user profile and live services are outside pytest.
LIVE = (
    "test_quiz_submission_guard", "test_video_speed_hold", "test_videoquiz_mock",
    "bench", "capture_font_fixture", "smoke_test", "live_study_browser",
    "live_search_channels", "live_workbuddy_version", "live_session_probe",
)
