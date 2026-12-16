import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from evals import runner


def test_dual_track_blind_evals_both_pass():
    res = runner.run_evals(track="all")
    assert set(res["tracks"].keys()) == {"standard", "mdop"}

    track_a = res["tracks"]["standard"]
    assert track_a["passed"] is True, f"Track A failed: {track_a}"
    assert track_a["table_metrics"]["role_detail_accuracy"] >= 0.85
    assert track_a["table_metrics"]["grain_iou_pass_rate"] >= 0.80
    assert track_a["table_metrics"]["obt_false_positive_rate"] == 0.0
    assert track_a["invariant_metrics"]["invariant_recall"] == 1.0

    track_b = res["tracks"]["mdop"]
    assert track_b["passed"] is True, f"Track B failed: {track_b}"
    assert track_b["table_metrics"]["role_detail_accuracy"] >= 0.85
    assert track_b["invariant_metrics"]["invariant_recall"] == 1.0
    assert track_b["invariant_metrics"]["forbidden_fp_count"] == 0

    assert res["overall_passed"] is True
