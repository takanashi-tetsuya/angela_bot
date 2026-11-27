"""Eight virtual hours of the production scheduler, capture loop, speech policy and stores."""
import json
import subprocess
import sys


def test_eight_hour_screen_and_behavior_endurance():
    run = subprocess.run([sys.executable, "-m", "scripts.benchmark_screen_awareness", "--hours", "8"],
                         capture_output=True, text=True, timeout=180, check=True)
    report = json.loads(run.stdout)
    counts, hours = report["counts"], report["simulated_hours"]
    assert hours == 8
    assert counts["frames"] == 3000 * hours
    assert 0 < counts["visual_calls"] <= 10 * hours
    assert counts["static_reinferences"] == 0
    assert counts["first_attention_chart"] == counts["retained_chart_id"] == hours
    assert len(report["first_attention_delay_s"]) == hours and max(report["first_attention_delay_s"]) <= 2
    assert counts["mixed_targets"] == 0 and counts["peak_objects"] >= 2
    assert counts["finished_inspections"] >= 2 * hours
    assert counts["skill_receipts"] >= counts["finished_inspections"] * 4
    assert report["verified_skill_types"] >= 5
    assert sum(report["behavior_issued"].values()) > hours * 20
    assert counts["adjacent_repeat"] < sum(report["behavior_issued"].values()) * .15
    assert report["behavior_terminal"]["completed"] > 0 and "running" not in report["behavior_terminal"]
    assert counts["visual_failures"] == counts["recoveries_after_vision_error"] == hours
    assert counts["cognition_failures"] == report["decision_calls_charged"] == 4
    assert counts["tts_failures"] == counts["voice_errors"] > 0
    assert counts["sensitive_detections"] == counts["revoke_during_skill"] == hours
    assert counts["portal_closes"] == counts["model_closes"] == report["screen_statuses"]["revoked"] == hours
    assert counts["revoked_seconds"] == hours * 600
    for field in ("revoked_state_retained", "sensitive_world_retained", "private_log_hits",
                  "private_sql_writes", "private_event_hits", "private_file_hits", "unexpected_files"):
        assert counts[field] == 0, field
    assert counts["files_scanned"] >= 3 and report["retained_event_rows"] <= 256
    assert len(report["rss_at_hour_end_mib"]) == hours
    assert report["peak_rss_mib"] >= max(report["rss_at_hour_end_mib"])
