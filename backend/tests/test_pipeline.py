"""
Unit & Integration Tests for the HorseVision 4-Stage Biomechanical Pipeline.
"""

from __future__ import annotations

import math
from pathlib import Path
import sys

import cv2
import numpy as np

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from main import DEMO_VIDEOS, run_full_pipeline
from pipeline.kinematics_dlc import DLCKinematicsEngine, compute_internal_angle_deg
from pipeline.pose_extractor import DLC_KEYPOINT_NAMES, EquinePoseExtractor
from pipeline.quality_gate import RHDAQualityGate


def test_internal_angle_trigonometry():
    assert math.isclose(compute_internal_angle_deg((1.0, 0.0), (0.0, 0.0), (0.0, 1.0)), 90.0, abs_tol=1e-4)
    assert math.isclose(compute_internal_angle_deg((-1.0, 0.0), (0.0, 0.0), (1.0, 0.0)), 180.0, abs_tol=1e-4)
    assert math.isclose(compute_internal_angle_deg((1.0, 0.0), (0.0, 0.0), (0.5, math.sqrt(3) / 2.0)), 60.0, abs_tol=1e-4)


def test_quality_gate_lateral_and_rejection():
    gate = RHDAQualityGate()

    # Frame with tall portrait vertical box (width < height) should fail lateral aspect ratio check
    portrait_frame = np.full((720, 1280, 3), 210, dtype=np.uint8)
    cv2.rectangle(portrait_frame, (580, 120), (680, 560), (25, 35, 70), -1)  # 100x440 -> AR ~ 0.23

    # Blank empty frame should fail detection
    empty_frame = np.full((720, 1280, 3), 210, dtype=np.uint8)

    records, summary = gate.process_frames([portrait_frame, empty_frame], fps=30.0)
    assert len(records) == 2
    assert records[0].passed is False
    assert records[0].rejection_reason == "non_lateral_aspect_ratio"
    assert records[1].passed is False
    assert summary["valid_frames"] == 0
    assert summary["rejected_frames"] == 2


def test_savgol_pose_extraction_and_smoothing():
    cap = cv2.VideoCapture(str(DEMO_VIDEOS["symmetric"]))
    frames = []
    for _ in range(30):
        ok, frame = cap.read()
        if not ok:
            break
        frames.append(frame)
    cap.release()

    gate = RHDAQualityGate()
    qrecs, qsum = gate.process_frames(frames, fps=30.0)
    assert qsum["valid_frames"] == 30
    assert qsum["lateral_view_confirmed"] is True

    extractor = EquinePoseExtractor(savgol_window=7, savgol_polyorder=3)
    poses, psum = extractor.extract_poses(frames, qrecs)
    assert len(poses) == 30
    assert psum["jitter_reduction_pct"] > 0.0
    for pose in poses:
        assert set(pose["keypoints_norm"].keys()) == set(DLC_KEYPOINT_NAMES)
        for x, y in pose["keypoints_norm"].values():
            assert 0.0 <= x <= 1.0
            assert 0.0 <= y <= 1.0


def test_full_pipeline_symmetric_trot():
    res = run_full_pipeline(DEMO_VIDEOS["symmetric"], "/api/videos/demo_horse_trot.mp4", "demo_horse_trot.mp4")
    assert res["quality_gate"]["lateral_view_confirmed"] is True
    assert res["quality_gate"]["pass_rate_pct"] >= 95.0
    assert res["kinematics_summary"]["stride_length_normalized"] > 0.8
    assert res["kinematics_summary"]["savgol_window"] == 7
    assert res["kinematics_summary"]["savgol_polyorder"] == 3

    for limb in ("LF", "RF", "LH", "RH"):
        assert res["limbs"][limb]["stance_ms"] > 200.0
        assert res["limbs"][limb]["swing_ms"] > 200.0
        assert res["limbs"][limb]["rom_deg"] > 35.0

    sym = res["symmetry_report"]
    assert sym["global_score"] >= 88
    assert sym["status"] == "optimal"
    assert sym["badge_color"] == "#10B981"
    assert sym["anterior_asymmetry_pct"] <= 10.0
    assert sym["posterior_asymmetry_pct"] <= 10.0
    assert sym["affected_limb"] is None


def test_full_pipeline_asymmetric_lh_lameness():
    res = run_full_pipeline(DEMO_VIDEOS["asymmetry"], "/api/videos/demo_horse_asymmetry.mp4", "demo_horse_asymmetry.mp4")
    sym = res["symmetry_report"]
    assert sym["status"] == "alert"
    assert sym["badge_color"] == "#EF4444"
    assert sym["posterior_asymmetry_pct"] > 15.0
    assert sym["affected_limb"] == "LH"
    assert any(f["affected_limb"] == "LH" for f in sym["findings"])


def test_viterbi_limb_tracker_prevents_crossover_swaps():
    n_frames = 90
    n_kpts = len(DLC_KEYPOINT_NAMES)
    k_idx = {k: i for i, k in enumerate(DLC_KEYPOINT_NAMES)}
    gt = np.zeros((n_frames, n_kpts, 2), dtype=np.float64)
    t = np.arange(n_frames, dtype=np.float64)
    omega = 2.0 * math.pi / 24.0  # 24-frame stride cycle

    # Axial trunk
    gt[:, k_idx["nostrils"]] = np.column_stack([np.full(n_frames, 430.0), np.full(n_frames, 145.0)])
    gt[:, k_idx["poll"]] = np.column_stack([np.full(n_frames, 405.0), np.full(n_frames, 110.0)])
    gt[:, k_idx["withers"]] = np.column_stack([np.full(n_frames, 345.0), np.full(n_frames, 130.0)])
    gt[:, k_idx["hip"]] = np.column_stack([np.full(n_frames, 215.0), np.full(n_frames, 132.0)])

    # Diagonal trot: LF & RH at phase 0, RF & LH at phase pi
    for pfx, base_x, phase, mid_key, prox_key in (
        ("lf", 345.0, 0.0, "knee", "shoulder"),
        ("rf", 345.0, math.pi, "knee", "shoulder"),
        ("lh", 215.0, math.pi, "hock", "stifle"),
        ("rh", 215.0, 0.0, "hock", "stifle"),
    ):
        swing_x = 38.0 * np.sin(omega * t + phase)
        lift_y = np.maximum(0.0, np.cos(omega * t + phase)) * 18.0
        hoof_x = base_x + swing_x
        hoof_y = 300.0 - lift_y
        mid_x = base_x + 0.55 * swing_x + (-6.0 if pfx.endswith("h") else 4.0)
        mid_y = 240.0 - 0.5 * lift_y
        prox_x = base_x + 0.18 * swing_x
        prox_y = 180.0 - 0.2 * lift_y
        gt[:, k_idx[f"{pfx}_hoof"]] = np.column_stack([hoof_x, hoof_y])
        gt[:, k_idx[f"{pfx}_{mid_key}"]] = np.column_stack([mid_x, mid_y])
        gt[:, k_idx[f"{pfx}_{prox_key}"]] = np.column_stack([prox_x, prox_y])

    corrupted = gt.copy()
    confs = np.ones((n_frames, n_kpts), dtype=np.float64) * 0.95

    # Inject 20-frame raw L/R swap on hindlimb chain (frames 30..49)
    for lk, rk in (("lh_hoof", "rh_hoof"), ("lh_hock", "rh_hock"), ("lh_stifle", "rh_stifle")):
        li, ri = k_idx[lk], k_idx[rk]
        tmp = corrupted[30:50, li].copy()
        corrupted[30:50, li] = corrupted[30:50, ri]
        corrupted[30:50, ri] = tmp

    # Inject 3-frame crossover collapse onto near limb (RH) with dropped far confidence (frames 14..16)
    corrupted[14:17, k_idx["lh_hoof"]] = corrupted[14:17, k_idx["rh_hoof"]]
    confs[14:17, k_idx["lh_hoof"]] = 0.35

    # Inject 1-frame 80px outlier spike on rh_hock (frame 65)
    corrupted[65, k_idx["rh_hock"], 0] += 80.0

    fixed = EquinePoseExtractor._stabilize_contralateral_limbs(corrupted, conf_matrix=confs)

    lh_err = np.sqrt(np.mean(np.sum((fixed[:, k_idx["lh_hoof"]] - gt[:, k_idx["lh_hoof"]]) ** 2, axis=1)))
    rh_err = np.sqrt(np.mean(np.sum((fixed[:, k_idx["rh_hoof"]] - gt[:, k_idx["rh_hoof"]]) ** 2, axis=1)))
    hock_spike_err = float(np.linalg.norm(fixed[65, k_idx["rh_hock"]] - gt[65, k_idx["rh_hock"]]))
    assert lh_err < 5.0
    assert rh_err < 5.0
    assert hock_spike_err < 5.0


def test_rolling_ground_stance_under_camera_drift():
    n_frames = 120
    fps = 30.0
    t = np.arange(n_frames, dtype=np.float64)
    omega = 2.0 * math.pi * 1.45 / fps  # 1.45 Hz stride frequency
    drift_y = 22.5 * np.sin(2.0 * math.pi * 0.22 * t / fps)  # 45px peak-to-peak slow handheld camera drift

    poses = []
    for idx in range(n_frames):
        dy = float(drift_y[idx])
        bounce_y = -6.0 * math.cos(2.0 * omega * t[idx])  # symmetric 2*f1 trot bounce
        kpts = {
            "poll": [405.0, 110.0 + dy + bounce_y],
            "nostrils": [430.0, 145.0 + dy + bounce_y],
            "withers": [345.0, 130.0 + dy + bounce_y],
            "hip": [215.0, 132.0 + dy + bounce_y],
        }
        for pfx, base_x, phase, mid_key, prox_key in (
            ("lf", 345.0, 0.0, "knee", "shoulder"),
            ("rf", 345.0, math.pi, "knee", "shoulder"),
            ("lh", 215.0, math.pi, "hock", "stifle"),
            ("rh", 215.0, 0.0, "hock", "stifle"),
        ):
            sx = 40.0 * math.sin(omega * t[idx] + phase)
            lift = max(0.0, math.cos(omega * t[idx] + phase)) * 24.0
            kpts[f"{pfx}_hoof"] = [base_x + sx, 300.0 + dy - lift]
            kpts[f"{pfx}_fetlock"] = [base_x + 0.85 * sx, 282.0 + dy - 0.8 * lift]
            kpts[f"{pfx}_{mid_key}"] = [base_x + 0.55 * sx, 240.0 + dy - 0.5 * lift]
            kpts[f"{pfx}_{prox_key}"] = [base_x + 0.2 * sx, 180.0 + dy - 0.2 * lift]

        poses.append({"frame_index": idx, "keypoints_px": kpts, "keypoints_norm": {}, "confidence": {}})

    kin = DLCKinematicsEngine().analyze(poses, fps=fps, facing_direction="right")
    for limb in ("LF", "RF", "LH", "RH"):
        assert len(kin["limb_phases"][limb]["stance_intervals"]) >= 3
        assert kin["limb_phases"][limb]["stance_ms"] > 180.0

    from pipeline.symmetry_engine import EquineSymmetryEngine

    sym = EquineSymmetryEngine().analyze(poses, kin, {"pass_rate_pct": 100.0}, fps=fps)
    rep = sym["symmetry_report"]
    assert rep["head_nod_mm"] < 15.0
    assert rep["pelvic_asymmetry_mm"] < 15.0


def test_per_frame_facing_handles_uturn_back_and_forth():
    n_frames = 120
    fps = 30.0
    n_kpts = len(DLC_KEYPOINT_NAMES)
    k_idx = {k: i for i, k in enumerate(DLC_KEYPOINT_NAMES)}
    gt = np.zeros((n_frames, n_kpts, 2), dtype=np.float64)
    t = np.arange(n_frames, dtype=np.float64)
    omega = 2.0 * math.pi * 1.5 / fps

    for idx in range(n_frames):
        f_sign = 1.0 if idx < 60 else -1.0
        gt[idx, k_idx["nostrils"]] = [320.0 + f_sign * 105.0, 145.0]
        gt[idx, k_idx["poll"]] = [320.0 + f_sign * 85.0, 110.0]
        gt[idx, k_idx["withers"]] = [320.0 + f_sign * 25.0, 130.0]
        gt[idx, k_idx["hip"]] = [320.0 - f_sign * 95.0, 132.0]
        for pfx, base_off, phase, mid_key, prox_key in (
            ("lf", 25.0, 0.0, "knee", "shoulder"),
            ("rf", 25.0, math.pi, "knee", "shoulder"),
            ("lh", -95.0, math.pi, "hock", "stifle"),
            ("rh", -95.0, 0.0, "hock", "stifle"),
        ):
            bx = 320.0 + f_sign * base_off
            sx = f_sign * 38.0 * math.sin(omega * t[idx] + phase)
            lift = max(0.0, math.cos(omega * t[idx] + phase)) * 20.0
            gt[idx, k_idx[f"{pfx}_hoof"]] = [bx + sx, 300.0 - lift]
            gt[idx, k_idx[f"{pfx}_{mid_key}"]] = [bx + 0.55 * sx, 240.0 - 0.5 * lift]
            gt[idx, k_idx[f"{pfx}_{prox_key}"]] = [bx + 0.2 * sx, 180.0 - 0.2 * lift]

    confs = np.ones((n_frames, n_kpts), dtype=np.float64) * 0.95
    fixed = EquinePoseExtractor._stabilize_contralateral_limbs(gt, conf_matrix=confs)

    # Diagonal correlation must stay > 0.9 in BOTH passes (0..59 facing right, 60..119 facing left)
    for lo, hi in ((0, 60), (60, 120)):
        dlf = fixed[lo:hi, k_idx["lf_hoof"], 0] - fixed[lo:hi, k_idx["rf_hoof"], 0]
        drh = fixed[lo:hi, k_idx["rh_hoof"], 0] - fixed[lo:hi, k_idx["lh_hoof"], 0]
        assert float(np.corrcoef(dlf, drh)[0, 1]) > 0.9

    poses = [
        {
            "frame_index": idx,
            "keypoints_px": {k: fixed[idx, k_idx[k]].tolist() for k in DLC_KEYPOINT_NAMES},
            "keypoints_norm": {},
            "confidence": {},
        }
        for idx in range(n_frames)
    ]
    kin = DLCKinematicsEngine().analyze(poses, fps=fps, facing_direction="right")
    for limb in ("LF", "RF", "LH", "RH"):
        assert len(kin["limb_phases"][limb]["stance_intervals"]) >= 4


def test_viterbi_suppresses_short_micro_swaps():
    n_frames = 90
    n_kpts = len(DLC_KEYPOINT_NAMES)
    k_idx = {k: i for i, k in enumerate(DLC_KEYPOINT_NAMES)}
    gt = np.zeros((n_frames, n_kpts, 2), dtype=np.float64)
    t = np.arange(n_frames, dtype=np.float64)
    omega = 2.0 * math.pi / 24.0

    gt[:, k_idx["nostrils"]] = np.column_stack([np.full(n_frames, 430.0), np.full(n_frames, 145.0)])
    gt[:, k_idx["poll"]] = np.column_stack([np.full(n_frames, 405.0), np.full(n_frames, 110.0)])
    gt[:, k_idx["withers"]] = np.column_stack([np.full(n_frames, 345.0), np.full(n_frames, 130.0)])
    gt[:, k_idx["hip"]] = np.column_stack([np.full(n_frames, 215.0), np.full(n_frames, 132.0)])

    for pfx, base_x, phase, mid_key, prox_key in (
        ("lf", 345.0, 0.0, "knee", "shoulder"),
        ("rf", 345.0, math.pi, "knee", "shoulder"),
        ("lh", 215.0, math.pi, "hock", "stifle"),
        ("rh", 215.0, 0.0, "hock", "stifle"),
    ):
        sx = 38.0 * np.sin(omega * t + phase)
        lift = np.maximum(0.0, np.cos(omega * t + phase)) * 18.0
        gt[:, k_idx[f"{pfx}_hoof"]] = np.column_stack([base_x + sx, 300.0 - lift])
        gt[:, k_idx[f"{pfx}_{mid_key}"]] = np.column_stack([base_x + 0.55 * sx, 240.0 - 0.5 * lift])
        gt[:, k_idx[f"{pfx}_{prox_key}"]] = np.column_stack([base_x + 0.18 * sx, 180.0 - 0.2 * lift])

    corrupted = gt.copy()
    confs = np.ones((n_frames, n_kpts), dtype=np.float64) * 0.95
    # Inject two short 8-frame hindlimb micro-swaps (e.g. frames 18..25 and 54..61)
    for lo, hi in ((18, 26), (54, 62)):
        for lk, rk in (("lh_hoof", "rh_hoof"), ("lh_hock", "rh_hock"), ("lh_stifle", "rh_stifle")):
            li, ri = k_idx[lk], k_idx[rk]
            tmp = corrupted[lo:hi, li].copy()
            corrupted[lo:hi, li] = corrupted[lo:hi, ri]
            corrupted[lo:hi, ri] = tmp

    fixed = EquinePoseExtractor._stabilize_contralateral_limbs(corrupted, conf_matrix=confs)
    lh_err = np.sqrt(np.mean(np.sum((fixed[:, k_idx["lh_hoof"]] - gt[:, k_idx["lh_hoof"]]) ** 2, axis=1)))
    rh_err = np.sqrt(np.mean(np.sum((fixed[:, k_idx["rh_hoof"]] - gt[:, k_idx["rh_hoof"]]) ** 2, axis=1)))
    assert lh_err < 3.0
    assert rh_err < 3.0


def test_modal_cotracker_segment_splitting_and_refinement(monkeypatch, tmp_path):
    """Phase 2 Modal CoTracker3 helper splits directional runs and falls back safely."""
    import main as main_mod

    poses = []
    for i in range(120):
        facing_right = i < 60
        nos_x = 0.7 if facing_right else 0.3
        hip_x = 0.3 if facing_right else 0.7
        poses.append({
            "frame_index": i,
            "keypoints_norm": {
                "nostrils": [nos_x, 0.3],
                "hip": [hip_x, 0.3],
                "lh_hoof": [0.40, 0.80],
                "rh_hoof": [0.55, 0.80],
                "lf_hoof": [0.60, 0.80],
                "rf_hoof": [0.70, 0.80],
            },
            "keypoints_px": {
                "lh_hoof": [400.0, 800.0],
                "rh_hoof": [550.0, 800.0],
            },
            "confidence": {"lh_hoof": 0.9, "rh_hoof": 0.9, "lf_hoof": 0.9, "rf_hoof": 0.9},
        })

    segs = main_mod._build_cotracker_segments(poses, max_seg_len=50)
    assert len(segs) == 4  # [0..50, 50..60, 60..110, 110..120]
    assert all(s["end"] - s["start"] <= 50 for s in segs)

    dummy_vid = tmp_path / "clip.mp4"
    dummy_vid.write_bytes(b"fake-mp4")

    # 1. Unset MODAL_TRACKER_URL -> fallback False
    monkeypatch.delenv("MODAL_TRACKER_URL", raising=False)
    assert main_mod._refine_poses_with_modal_cotracker(dummy_vid, poses, 1000, 1000) is False

    # 2. HTTP error -> fallback False without crash
    monkeypatch.setenv("MODAL_TRACKER_URL", "https://example.modal.run")
    def _fail_post(*args, **kwargs):
        raise RuntimeError("network down")
    monkeypatch.setattr(main_mod.httpx, "post", _fail_post)
    assert main_mod._refine_poses_with_modal_cotracker(dummy_vid, poses, 1000, 1000) is False

    # 3. Valid 200 response -> swaps entire L/R chain when CoTracker3 indicates swap,
    #    while preserving exact RTMPose joint coordinates (no background drift)
    class _FakeResp:
        status_code = 200
        def json(self):
            return {
                "tracks_norm": {
                    "lh_hock": [[0.55, 0.70]] * 120,
                    "lh_hoof": [[0.55, 0.80]] * 120,
                    "rh_hock": [[0.40, 0.70]] * 120,
                    "rh_hoof": [[0.40, 0.80]] * 120,
                },
                "visibility": {
                    "lh_hock": [1.0] * 120,
                    "lh_hoof": [1.0] * 120,
                    "rh_hock": [1.0] * 120,
                    "rh_hoof": [1.0] * 120,
                },
            }

    monkeypatch.setattr(main_mod.httpx, "post", lambda *a, **kw: _FakeResp())
    assert main_mod._refine_poses_with_modal_cotracker(dummy_vid, poses, 1000, 1000) is True
    assert poses[10]["keypoints_norm"]["lh_hoof"] == [0.55, 0.80]
    assert poses[10]["keypoints_norm"]["rh_hoof"] == [0.40, 0.80]
    assert poses[10]["keypoints_px"]["lh_hoof"] == [550.0, 800.0]
    assert poses[10]["keypoints_px"]["rh_hoof"] == [400.0, 800.0]


def test_viterbi_prevents_crossover_bounce_and_uses_diagonal_trot_prior():
    """Reproduces 2-frame early raw swaps before crossover on 3 consecutive trot strides."""
    n_frames = 96
    n_kpts = len(DLC_KEYPOINT_NAMES)
    k_idx = {k: i for i, k in enumerate(DLC_KEYPOINT_NAMES)}
    gt = np.zeros((n_frames, n_kpts, 2), dtype=np.float64)
    t = np.arange(n_frames, dtype=np.float64)
    omega = 2.0 * math.pi / 24.0

    gt[:, k_idx["nostrils"]] = np.column_stack([np.full(n_frames, 430.0), np.full(n_frames, 145.0)])
    gt[:, k_idx["poll"]] = np.column_stack([np.full(n_frames, 405.0), np.full(n_frames, 110.0)])
    gt[:, k_idx["withers"]] = np.column_stack([np.full(n_frames, 345.0), np.full(n_frames, 130.0)])
    gt[:, k_idx["hip"]] = np.column_stack([np.full(n_frames, 215.0), np.full(n_frames, 132.0)])

    for pfx, base_x, phase, mid_key, prox_key in (
        ("lf", 345.0, 0.0, "knee", "shoulder"),
        ("rf", 345.0, math.pi, "knee", "shoulder"),
        ("lh", 215.0, math.pi, "hock", "stifle"),
        ("rh", 215.0, 0.0, "hock", "stifle"),
    ):
        sx = 38.0 * np.sin(omega * t + phase)
        lift = np.maximum(0.0, np.cos(omega * t + phase)) * 18.0
        gt[:, k_idx[f"{pfx}_hoof"]] = np.column_stack([base_x + sx, 300.0 - lift])
        gt[:, k_idx[f"{pfx}_{mid_key}"]] = np.column_stack([base_x + 0.55 * sx, 240.0 - 0.5 * lift])
        gt[:, k_idx[f"{pfx}_{prox_key}"]] = np.column_stack([base_x + 0.18 * sx, 180.0 - 0.2 * lift])

    corrupted = gt.copy()
    confs = np.ones((n_frames, n_kpts), dtype=np.float64) * 0.90
    # Inject 2-frame early swap right before 3 consecutive crossovers where LH is about to pass RH
    # (sin(omega*t + pi) crosses from negative to positive at t=12, 36, 60; keep swapped from t-2..t+10)
    for c_t in (12, 36, 60):
        lo, hi = c_t - 2, c_t + 10
        for lk, rk in (("lh_hoof", "rh_hoof"), ("lh_hock", "rh_hock"), ("lh_stifle", "rh_stifle")):
            li, ri = k_idx[lk], k_idx[rk]
            tmp = corrupted[lo:hi, li].copy()
            corrupted[lo:hi, li] = corrupted[lo:hi, ri]
            corrupted[lo:hi, ri] = tmp

    fixed = EquinePoseExtractor._stabilize_contralateral_limbs(corrupted, conf_matrix=confs)
    lh_err = np.sqrt(np.mean(np.sum((fixed[:, k_idx["lh_hoof"]] - gt[:, k_idx["lh_hoof"]]) ** 2, axis=1)))
    rh_err = np.sqrt(np.mean(np.sum((fixed[:, k_idx["rh_hoof"]] - gt[:, k_idx["rh_hoof"]]) ** 2, axis=1)))
    assert lh_err < 3.0
    assert rh_err < 3.0
    lh_behind_frac = float(np.mean(fixed[:, k_idx["lh_hoof"], 0] < fixed[:, k_idx["rh_hoof"], 0]))
    assert 0.35 <= lh_behind_frac <= 0.65


def test_distal_cannon_floor_restores_retracted_hoof():
    """Restores distal hoof position when SimCC paw slides upward along the cannon bone."""
    n_frames = 40
    n_kpts = len(DLC_KEYPOINT_NAMES)
    k_idx = {k: i for i, k in enumerate(DLC_KEYPOINT_NAMES)}
    gt = np.zeros((n_frames, n_kpts, 2), dtype=np.float64)
    t = np.arange(n_frames, dtype=np.float64)
    omega = 2.0 * math.pi / 20.0

    gt[:, k_idx["nostrils"]] = np.column_stack([np.full(n_frames, 430.0), np.full(n_frames, 145.0)])
    gt[:, k_idx["poll"]] = np.column_stack([np.full(n_frames, 405.0), np.full(n_frames, 110.0)])
    gt[:, k_idx["withers"]] = np.column_stack([np.full(n_frames, 345.0), np.full(n_frames, 130.0)])
    gt[:, k_idx["hip"]] = np.column_stack([np.full(n_frames, 215.0), np.full(n_frames, 132.0)])

    for pfx, base_x, phase, mid_key, prox_key in (
        ("lf", 345.0, 0.0, "knee", "shoulder"),
        ("rf", 345.0, math.pi, "knee", "shoulder"),
        ("lh", 215.0, math.pi, "hock", "stifle"),
        ("rh", 215.0, 0.0, "hock", "stifle"),
    ):
        sx = 30.0 * np.sin(omega * t + phase)
        gt[:, k_idx[f"{pfx}_{prox_key}"]] = np.column_stack([base_x + 0.15 * sx, np.full(n_frames, 180.0)])
        gt[:, k_idx[f"{pfx}_{mid_key}"]] = np.column_stack([base_x + 0.50 * sx, np.full(n_frames, 240.0)])
        # Keep rigid cannon length = 60px below hock/knee
        dx_c = 0.50 * sx
        dy_c = np.sqrt(np.maximum(1.0, 60.0**2 - dx_c**2))
        gt[:, k_idx[f"{pfx}_hoof"]] = np.column_stack([base_x + 0.50 * sx + dx_c * 0.4, 240.0 + dy_c])
        gt[:, k_idx[f"{pfx}_fetlock"]] = 0.32 * gt[:, k_idx[f"{pfx}_{mid_key}"]] + 0.68 * gt[:, k_idx[f"{pfx}_hoof"]]

    corrupted = gt.copy()
    hi, mi = k_idx["lh_hoof"], k_idx["lh_hock"]
    # Slide lh_hoof 35% up the cannon bone on frames 15..19
    corrupted[15:20, hi] = corrupted[15:20, mi] + 0.65 * (corrupted[15:20, hi] - corrupted[15:20, mi])

    confs = np.ones((n_frames, n_kpts), dtype=np.float64) * 0.90
    fixed = EquinePoseExtractor._stabilize_contralateral_limbs(corrupted, conf_matrix=confs)

    ref_len = float(np.median(np.hypot(gt[:, hi, 0] - gt[:, mi, 0], gt[:, hi, 1] - gt[:, mi, 1])))
    fixed_lens = np.hypot(fixed[15:20, hi, 0] - fixed[15:20, mi, 0], fixed[15:20, hi, 1] - fixed[15:20, mi, 1])
    assert float(np.min(fixed_lens)) >= 0.85 * ref_len
    # Normal frames should stay untouched (within < 1px)
    normal_err = np.max(np.hypot(fixed[0:10, hi, 0] - gt[0:10, hi, 0], fixed[0:10, hi, 1] - gt[0:10, hi, 1]))
    assert float(normal_err) < 1.0


def test_dorsal_back_rom_calibrated_without_fake_offset():
    """Verifies dorsal ROM uses trunk vertical stance/suspension phase with zero +3.2 deg offset."""
    engine = DLCKinematicsEngine()
    n_frames = 96
    fps = 30.0

    def _make_poses(trunk_amp_px: float):
        poses = []
        omega = 2.0 * math.pi / 24.0
        for i in range(n_frames):
            ph = omega * i
            # Trot trunk oscillates at 2x stride frequency: +dy downward at mid-stance, -dy upward at suspension
            dy = trunk_amp_px * math.sin(2.0 * ph)
            kpts = {
                "poll": [405.0, 110.0 + dy],
                "nostrils": [430.0, 145.0 + dy],
                "withers": [345.0, 130.0 + dy],
                "hip": [215.0, 130.0 + dy],
                "lf_shoulder": [345.0, 180.0 + dy], "rf_shoulder": [345.0, 180.0 + dy],
                "lf_knee": [345.0, 240.0 + 0.5 * dy], "rf_knee": [345.0, 240.0 + 0.5 * dy],
                "lf_fetlock": [345.0, 275.0], "rf_fetlock": [345.0, 275.0],
                "lf_hoof": [345.0 + 30.0 * math.sin(ph), 300.0 - max(0.0, math.cos(ph)) * 12.0],
                "rf_hoof": [345.0 - 30.0 * math.sin(ph), 300.0 - max(0.0, -math.cos(ph)) * 12.0],
                "lh_stifle": [215.0, 180.0 + dy], "rh_stifle": [215.0, 180.0 + dy],
                "lh_hock": [215.0, 240.0 + 0.5 * dy], "rh_hock": [215.0, 240.0 + 0.5 * dy],
                "lh_fetlock": [215.0, 275.0], "rh_fetlock": [215.0, 275.0],
                "lh_hoof": [215.0 - 30.0 * math.sin(ph), 300.0 - max(0.0, -math.cos(ph)) * 12.0],
                "rh_hoof": [215.0 + 30.0 * math.sin(ph), 300.0 - max(0.0, math.cos(ph)) * 12.0],
            }
            poses.append({"frame_index": i, "keypoints_px": kpts, "keypoints_norm": kpts})
        return poses

    flat_kin = engine.analyze(_make_poses(0.0), fps=fps, facing_direction="right")
    assert flat_kin["back_rom_deg"] == 0.0

    trot_poses = _make_poses(5.0)
    trot_kin = engine.analyze(trot_poses, fps=fps, facing_direction="right")
    assert 3.0 <= trot_kin["back_rom_deg"] <= 6.0
    assert len(trot_kin["back_flexion_deg"]) == n_frames
    assert "back_flexion_deg" in trot_kin["per_frame"][0]
    # Mid-stance (lowest trunk: sin(2*ph)=+1 at i=3,15,...) -> negative flexion (extension)
    # Suspension (highest trunk: sin(2*ph)=-1 at i=9,21,...) -> positive flexion
    assert trot_kin["back_flexion_deg"][27] < -0.5
    assert trot_kin["back_flexion_deg"][33] > 0.5


def test_camera_vertical_jolt_cancelled_by_ground_reference():
    """Simultaneous 45px vertical camera jolt across all keypoints is cancelled by ground_cam_y_px."""
    from pipeline.symmetry_engine import EquineSymmetryEngine

    kin_engine = DLCKinematicsEngine()
    sym_engine = EquineSymmetryEngine()
    n_frames = 120
    fps = 30.0
    poses = []
    omega = 2.0 * math.pi / 24.0
    for i in range(n_frames):
        ph = omega * i
        # Inject a sharp 45px upward camera jolt over frames 70..90 across ALL keypoints
        jolt = -45.0 * math.sin(math.pi * (i - 70) / 20.0) if 70 <= i <= 90 else 0.0
        dy = 4.0 * math.sin(2.0 * ph)
        kpts = {
            "poll": [405.0, 110.0 + dy + jolt],
            "nostrils": [430.0, 145.0 + dy + jolt],
            "withers": [345.0, 130.0 + dy + jolt],
            "hip": [215.0, 130.0 + dy + jolt],
            "lf_shoulder": [345.0, 180.0 + dy + jolt], "rf_shoulder": [345.0, 180.0 + dy + jolt],
            "lf_knee": [345.0, 240.0 + 0.5 * dy + jolt], "rf_knee": [345.0, 240.0 + 0.5 * dy + jolt],
            "lf_fetlock": [345.0, 275.0 + jolt], "rf_fetlock": [345.0, 275.0 + jolt],
            "lf_hoof": [345.0 + 30.0 * math.sin(ph), 300.0 - max(0.0, math.cos(ph)) * 10.0 + jolt],
            "rf_hoof": [345.0 - 30.0 * math.sin(ph), 300.0 - max(0.0, -math.cos(ph)) * 10.0 + jolt],
            "lh_stifle": [215.0, 180.0 + dy + jolt], "rh_stifle": [215.0, 180.0 + dy + jolt],
            "lh_hock": [215.0, 240.0 + 0.5 * dy + jolt], "rh_hock": [215.0, 240.0 + 0.5 * dy + jolt],
            "lh_fetlock": [215.0, 275.0 + jolt], "rh_fetlock": [215.0, 275.0 + jolt],
            "lh_hoof": [215.0 - 30.0 * math.sin(ph), 300.0 - max(0.0, -math.cos(ph)) * 10.0 + jolt],
            "rh_hoof": [215.0 + 30.0 * math.sin(ph), 300.0 - max(0.0, math.cos(ph)) * 10.0 + jolt],
        }
        poses.append({"frame_index": i, "keypoints_px": kpts, "keypoints_norm": kpts})

    kin = kin_engine.analyze(poses, fps=fps, facing_direction="right")
    sym = sym_engine.analyze(poses, kin, {"valid_frames": n_frames, "total_frames": n_frames, "valid_ratio": 1.0}, fps=fps)
    bf_jolt = np.max(np.abs(np.array(kin["back_flexion_deg"][70:90])))
    croup_jolt = np.max(np.abs(np.array(sym["time_series"]["croup_y_mm"][70:90])))
    assert float(bf_jolt) < 3.0
    assert float(croup_jolt) < 85.0
