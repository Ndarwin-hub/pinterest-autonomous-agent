from daily_ledger import DailyLedger


def make_ledger(tmp_path):
    ledger = DailyLedger(tmp_path / "ledger.sqlite")
    day = "2026-12-18"
    slots = [
        {"slot": i, "target_board_name": f"Board {i}", "target_board_id": f"board-{i}", "slot_kind": "board"}
        for i in range(1, 6)
    ]
    ledger.ensure_day(day, slots_spec=slots)
    return ledger, day


def test_current_day_asins_can_be_included_in_exclusion_set(tmp_path):
    ledger, day = make_ledger(tmp_path)
    ledger.mark_slot(1, status="processing", day=day, selected_asin="B089LLHMQL")
    assert "B089LLHMQL" not in ledger.historical_selected_asins(exclude_day=day)
    assert "B089LLHMQL" in ledger.historical_selected_asins(exclude_day=day, include_current_day=True)


def test_job_id_is_detected_across_slots_but_not_its_own_slot(tmp_path):
    ledger, day = make_ledger(tmp_path)
    ledger.mark_slot(1, status="success", day=day, selected_asin="B089LLHMQL", job_id="job-1", pinterest_verified=True)
    assert ledger.job_id_used("job-1", day=day, exclude_slot=2)
    assert not ledger.job_id_used("job-1", day=day, exclude_slot=1)


def test_ambiguous_job_slots_are_not_automatically_retried(tmp_path):
    ledger, day = make_ledger(tmp_path)
    ledger.mark_slot(1, status="failed_open", day=day, selected_asin="B089LLHMQL", job_id="job-1")
    ledger.mark_slot(2, status="failed_open", day=day, selected_asin="B0GWDKPQB5")
    ledger.mark_slot(3, status="partial", day=day, selected_asin="B089LLHMQL", job_id="job-2", pinterest_verified=True)
    ledger.mark_slot(4, status="deferred", day=day, selected_asin="B0GWDKPQB5", job_id="job-3")
    ledger.mark_slot(5, status="deferred", day=day)
    assert ledger.next_pending_slot(day, 1, 1) is None
    assert ledger.next_pending_slot(day, 2, 2)["slot"] == 2
    assert ledger.next_recovery_slot(day)["slot"] == 5
    assert not ledger.claim_recovery_slot(day, 3)
    assert ledger.claim_recovery_slot(day, 5)


def test_duplicate_successes_are_reconciled_without_touching_first_job(tmp_path):
    ledger, day = make_ledger(tmp_path)
    ledger.mark_slot(1, status="success", day=day, selected_asin="B089LLHMQL", job_id="job-1", pinterest_verified=True)
    ledger.mark_slot(2, status="success", day=day, selected_asin="B089LLHMQL", job_id="job-1", pinterest_verified=True)
    assert ledger.get_day_status(day)["success_count"] == 2
    result = ledger.reconcile_duplicate_successes(day)
    status = ledger.get_day_status(day)
    by_slot = {x["slot"]: x for x in status["slots"]}
    assert result["corrected_slots"] == [2]
    assert by_slot[1]["status"] == "success"
    assert by_slot[2]["status"] == "exhausted"
    assert status["success_count"] == 1
