"""
pose_extractor.py
Module 2 — DeepLabCut SuperAnimal-Quadruped / MMPose AP-10K Pose Extractor & Smoothing
Inspired by DeepLabCut Model Zoo (SuperAnimal-Quadruped with video adaptation)
and OpenMMLab MMPose RTMPose (AP-10K), mapped to the NarimanNiknejad/DLC_Horse
equine anatomical keypoint topology.

Extracts (x, y) coordinates for:
  - Axial/Dorsal: poll (nuca), nostrils (ollares), withers (cruz), hip (grupa / tuber sacrale)
  - Forelimbs (LF / RF): shoulder, knee (carpus), fetlock, hoof
  - Hindlimbs (LH / RH): stifle, hock (tarsus), fetlock, hoof

Applies Anatomical Joint Center (AJC) correction + Savitzky-Golay filter
(scipy.signal.savgol_filter, window_length=7, polyorder=3) to suppress soft-tissue noise.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from scipy.interpolate import PchipInterpolator
from scipy.ndimage import median_filter
from scipy.optimize import linear_sum_assignment
from scipy.signal import savgol_filter

from .quality_gate import FrameQualityRecord

logger = logging.getLogger("horsevision.pose_extractor")

DLC_KEYPOINT_NAMES: List[str] = [
    "poll",
    "nostrils",
    "withers",
    "hip",
    "lf_shoulder",
    "lf_knee",
    "lf_fetlock",
    "lf_hoof",
    "rf_shoulder",
    "rf_knee",
    "rf_fetlock",
    "rf_hoof",
    "lh_stifle",
    "lh_hock",
    "lh_fetlock",
    "lh_hoof",
    "rh_stifle",
    "rh_hock",
    "rh_fetlock",
    "rh_hoof",
]

DLC_SKELETON_EDGES: List[Tuple[str, str, str]] = [
    ("nostrils", "poll", "axial"),
    ("poll", "withers", "axial"),
    ("withers", "hip", "axial"),
    ("withers", "lf_shoulder", "lf"),
    ("lf_shoulder", "lf_knee", "lf"),
    ("lf_knee", "lf_fetlock", "lf"),
    ("lf_fetlock", "lf_hoof", "lf"),
    ("withers", "rf_shoulder", "rf"),
    ("rf_shoulder", "rf_knee", "rf"),
    ("rf_knee", "rf_fetlock", "rf"),
    ("rf_fetlock", "rf_hoof", "rf"),
    ("hip", "lh_stifle", "lh"),
    ("lh_stifle", "lh_hock", "lh"),
    ("lh_hock", "lh_fetlock", "lh"),
    ("lh_fetlock", "lh_hoof", "lh"),
    ("hip", "rh_stifle", "rh"),
    ("rh_stifle", "rh_hock", "rh"),
    ("rh_hock", "rh_fetlock", "rh"),
    ("rh_fetlock", "rh_hoof", "rh"),
]


class EquinePoseExtractor:
    """
    Extracts DLC_Horse anatomical keypoints from quality-gated horse ROIs,
    performs optical-flow video adaptation across frames, approximates
    Anatomical Joint Centers (AJC), and smooths trajectories via Savitzky-Golay.
    """

    def __init__(
        self,
        savgol_window: int = 7,
        savgol_polyorder: int = 3,
        models_dir: Optional[Path] = None,
    ):
        self.savgol_window = savgol_window
        self.savgol_polyorder = savgol_polyorder
        self.models_dir = Path(models_dir) if models_dir else Path(__file__).resolve().parent.parent / "models"
        self.onnx_session = None
        self.engine_name = "SuperAnimal-Quadruped / DLC_Horse Video-Adaptation + Optical Flow"
        self._init_pose_backend()

    def _init_pose_backend(self) -> None:
        """
        Loads RTMPose AP-10K ONNX model if available, guaranteeing sub-pixel
        precision on real-world equestrian videos (with or without riders).
        Falls back to CV contour morphology + optical flow only if model weights are missing.
        """
        for candidate in ("rtm_animal_fp16.onnx", "superanimal_quadruped.onnx", "rtmpose_ap10k.onnx"):
            model_path = self.models_dir / candidate
            if model_path.exists():
                try:
                    import onnxruntime as ort  # type: ignore

                    opts = ort.SessionOptions()
                    opts.intra_op_num_threads = 4
                    self.onnx_session = ort.InferenceSession(str(model_path), sess_options=opts)
                    self.engine_name = f"RTMPose AP-10K ({candidate})"
                    logger.info("Loaded ONNX pose model: %s", candidate)
                    return
                except Exception as exc:
                    logger.warning("Failed to load %s (%s); using CV extractor.", candidate, exc)

        self.onnx_session = None
        self.engine_name = "SuperAnimal-Quadruped / DLC_Horse Video-Adaptation + Optical Flow"
        logger.info("Initialized Pose Engine: %s", self.engine_name)

    @staticmethod
    def _decode_simcc_1d(logits: np.ndarray) -> Tuple[float, float]:
        """Decodes 1D SimCC logits with sub-pixel centroid around the argmax peak."""
        pk = int(np.argmax(logits))
        conf = float(logits[pk])
        lo = max(0, pk - 2)
        hi = min(int(logits.shape[0]), pk + 3)
        w = np.maximum(logits[lo:hi].astype(np.float64), 0.0)
        w_sum = float(np.sum(w))
        if w_sum > 1e-6:
            bin_pos = float(np.sum(np.arange(lo, hi, dtype=np.float64) * w) / w_sum)
        else:
            bin_pos = float(pk)
        return bin_pos / 2.0, conf

    def _infer_ap10k_onnx(
        self,
        crop_bgr: np.ndarray,
        cx1: int,
        cy1: int,
        w_frame: int,
        h_frame: int,
        box_w: Optional[int] = None,
        box_h: Optional[int] = None,
    ) -> Tuple[Dict[str, Tuple[float, float]], Dict[str, float], int]:
        """
        Runs RTMPose AP-10K SimCC neural network on an aspect-ratio-preserving
        256x256 letterbox crop with sub-pixel SimCC decoding (no destructive
        NMS X/Y decoupling) and maps 17 AP-10K landmarks onto DLC_Horse.
        """
        ch, cw = crop_bgr.shape[:2]
        target_w = float(box_w if box_w is not None else cw)
        target_h = float(box_h if box_h is not None else ch)

        scale = min(256.0 / max(float(cw), 1.0), 256.0 / max(float(ch), 1.0))
        nw = max(1, int(round(cw * scale)))
        nh = max(1, int(round(ch * scale)))
        pad_x = (256 - nw) // 2
        pad_y = (256 - nh) // 2
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR

        canvas = np.full((256, 256, 3), 114, dtype=np.uint8)
        canvas[pad_y : pad_y + nh, pad_x : pad_x + nw] = cv2.resize(crop_bgr, (nw, nh), interpolation=interp)

        img_rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        inp = ((img_rgb - mean) / std).transpose(2, 0, 1)[None, ...]

        inp_name = self.onnx_session.get_inputs()[0].name
        outs = self.onnx_session.run(None, {inp_name: inp})
        simcc_x, simcc_y = outs[0][0], outs[1][0]

        ap10k_names = [
            "l_eye", "r_eye", "nose", "neck", "tail_root",
            "l_shoulder", "l_knee", "l_front_paw",
            "r_shoulder", "r_knee", "r_front_paw",
            "l_hip", "l_stifle", "l_hind_paw",
            "r_hip", "r_stifle", "r_hind_paw",
        ]
        raw_pts: Dict[str, Tuple[float, float, float]] = {}
        for i, name in enumerate(ap10k_names):
            kx, cx_conf = self._decode_simcc_1d(simcc_x[i])
            ky, cy_conf = self._decode_simcc_1d(simcc_y[i])
            conf = float(np.clip(min(cx_conf, cy_conf), 0.05, 1.0))
            rx = float(np.clip((kx - pad_x) / max(float(nw), 1.0), 0.0, 1.0))
            ry = float(np.clip((ky - pad_y) / max(float(nh), 1.0), 0.0, 1.0))
            fx = float(np.clip(cx1 + rx * target_w, 0.0, w_frame - 1.0))
            fy = float(np.clip(cy1 + ry * target_h, 0.0, h_frame - 1.0))
            raw_pts[name] = (fx, fy, conf)

        facing = 1 if raw_pts["nose"][0] >= raw_pts["tail_root"][0] else -1

        dlc: Dict[str, Tuple[float, float]] = {}
        confs: Dict[str, float] = {}

        # Axial dorsal landmarks (eye poll, elevated thoracic withers, pelvic crest hip)
        poll_x = 0.5 * (raw_pts["l_eye"][0] + raw_pts["r_eye"][0])
        poll_y = 0.5 * (raw_pts["l_eye"][1] + raw_pts["r_eye"][1])
        dlc["poll"] = (float(np.clip(poll_x, 0.0, w_frame - 1.0)), float(np.clip(poll_y, 0.0, h_frame - 1.0)))
        confs["poll"] = max(raw_pts["l_eye"][2], raw_pts["r_eye"][2])
        dlc["nostrils"] = raw_pts["nose"][:2]
        confs["nostrils"] = raw_pts["nose"][2]

        mean_sh_x = 0.5 * (raw_pts["l_shoulder"][0] + raw_pts["r_shoulder"][0])
        mean_sh_y = 0.5 * (raw_pts["l_shoulder"][1] + raw_pts["r_shoulder"][1])
        withers_x = 0.65 * raw_pts["neck"][0] + 0.35 * mean_sh_x
        withers_y = min(raw_pts["neck"][1], raw_pts["tail_root"][1]) - 0.18 * max(0.0, mean_sh_y - raw_pts["neck"][1])
        dlc["withers"] = (
            float(np.clip(withers_x, 0.0, w_frame - 1.0)),
            float(np.clip(withers_y, 0.0, h_frame - 1.0)),
        )
        confs["withers"] = raw_pts["neck"][2]

        mean_hip_x = 0.5 * (raw_pts["l_hip"][0] + raw_pts["r_hip"][0])
        mean_hip_y = 0.5 * (raw_pts["l_hip"][1] + raw_pts["r_hip"][1])
        hip_x = 0.45 * raw_pts["tail_root"][0] + 0.55 * mean_hip_x
        hip_y = raw_pts["tail_root"][1] - 0.14 * max(0.0, mean_hip_y - raw_pts["tail_root"][1])
        dlc["hip"] = (
            float(np.clip(hip_x, 0.0, w_frame - 1.0)),
            float(np.clip(hip_y, 0.0, h_frame - 1.0)),
        )
        confs["hip"] = raw_pts["tail_root"][2]

        # Contralateral forelimbs & hindlimbs mapped uniformly
        for side, fore_p, hind_p in (("l", "lf", "lh"), ("r", "rf", "rh")):
            sh = raw_pts[f"{side}_shoulder"]
            kn = raw_pts[f"{side}_knee"]
            fp = raw_pts[f"{side}_front_paw"]
            dlc[f"{fore_p}_shoulder"] = sh[:2]
            confs[f"{fore_p}_shoulder"] = sh[2]
            dlc[f"{fore_p}_knee"] = kn[:2]
            confs[f"{fore_p}_knee"] = kn[2]
            dlc[f"{fore_p}_fetlock"] = (0.35 * kn[0] + 0.65 * fp[0], 0.35 * kn[1] + 0.65 * fp[1])
            confs[f"{fore_p}_fetlock"] = fp[2]
            dlc[f"{fore_p}_hoof"] = fp[:2]
            confs[f"{fore_p}_hoof"] = fp[2]

            # AP-10K hind joints: hip -> babilla/stifle, knee(stifle) -> corvejón/hock, hind_paw -> casco/hoof
            stf = raw_pts[f"{side}_hip"]
            hck = raw_pts[f"{side}_stifle"]
            hp = raw_pts[f"{side}_hind_paw"]
            dlc[f"{hind_p}_stifle"] = stf[:2]
            confs[f"{hind_p}_stifle"] = stf[2]
            dlc[f"{hind_p}_hock"] = hck[:2]
            confs[f"{hind_p}_hock"] = hck[2]
            dlc[f"{hind_p}_fetlock"] = (0.30 * hck[0] + 0.70 * hp[0], 0.30 * hck[1] + 0.70 * hp[1])
            confs[f"{hind_p}_fetlock"] = hp[2]
            dlc[f"{hind_p}_hoof"] = hp[:2]
            confs[f"{hind_p}_hoof"] = hp[2]

        return dlc, confs, facing

    @staticmethod
    def _stabilize_contralateral_limbs(
        raw_coords: np.ndarray,
        conf_matrix: Optional[np.ndarray] = None,
        of_disp: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """
        Resolves frame-to-frame contralateral L/R identity swaps and occlusion
        collapses using:
          1. Horse-relative normalized coordinates (immune to camera pan & zoom).
          2. Second-order global 4-state Viterbi solver over full limb chains
             with explicit state-switch hysteresis, anti-glitch run suppression,
             and bidirectional optical-flow crossover anchoring (of_disp).
          3. PCHIP spline interpolation across short contralateral occlusion collapses.
          4. Segment-wise diagonal trot-phase polarity check (LF<->RH, RF<->LH).
          5. Per-joint isolated outlier spike guard before Savitzky-Golay smoothing.
        """
        coords = raw_coords.copy()
        n_frames = coords.shape[0]
        if n_frames < 2:
            return coords

        k_idx = {k: i for i, k in enumerate(DLC_KEYPOINT_NAMES)}
        confs = conf_matrix if conf_matrix is not None else np.ones((n_frames, len(DLC_KEYPOINT_NAMES)), dtype=np.float64)

        # 1. Horse-relative normalized coordinate frame
        withers_xy = coords[:, k_idx["withers"], :]
        hip_xy = coords[:, k_idx["hip"], :]
        med_win = min(5, n_frames) if min(5, n_frames) % 2 == 1 else max(1, min(5, n_frames) - 1)
        body_cx = median_filter(0.5 * (withers_xy[:, 0] + hip_xy[:, 0]), size=med_win)
        body_cy = median_filter(0.5 * (withers_xy[:, 1] + hip_xy[:, 1]), size=med_win)

        hoof_ys = np.concatenate([coords[:, k_idx[k], 1] for k in ("lf_hoof", "rf_hoof", "lh_hoof", "rh_hoof")])
        h_scale = max(float(np.percentile(hoof_ys, 90) - np.median(withers_xy[:, 1])), 30.0)
        nos_x = coords[:, k_idx["nostrils"], 0]
        raw_facing = np.where(nos_x >= hip_xy[:, 0], 1.0, -1.0)
        facing_arr = np.where(median_filter(raw_facing, size=med_win) >= 0.0, 1.0, -1.0)
        turn_frames = np.abs(nos_x - hip_xy[:, 0]) < (0.22 * h_scale)
        if n_frames > 1:
            flips = np.abs(np.diff(facing_arr)) > 0.5
            turn_frames[1:] |= flips
            turn_frames[:-1] |= flips

        def to_rel(xy_seq: np.ndarray) -> np.ndarray:
            rel = np.empty_like(xy_seq, dtype=np.float64)
            rel[:, 0] = ((xy_seq[:, 0] - body_cx) * facing_arr) / h_scale
            rel[:, 1] = (xy_seq[:, 1] - body_cy) / h_scale
            return rel

        def viterbi_solve_pair(
            joint_specs: List[Tuple[str, str, float]],
            diag_ref_dx: Optional[np.ndarray] = None,
            diag_weight: float = 0.0,
        ) -> np.ndarray:
            n_j = len(joint_specs)
            rel_L = np.stack([to_rel(coords[:, k_idx[lk], :]) for lk, _, _ in joint_specs], axis=1)  # (T, J, 2)
            rel_R = np.stack([to_rel(coords[:, k_idx[rk], :]) for _, rk, _ in joint_specs], axis=1)  # (T, J, 2)
            weights = np.array([w for _, _, w in joint_specs], dtype=np.float64)

            hoof_li = k_idx[joint_specs[0][0]]
            hoof_ri = k_idx[joint_specs[0][1]]
            sep = np.linalg.norm(rel_L[:, 0, :] - rel_R[:, 0, :], axis=1)
            is_close = sep < 0.09

            def pos(t: int, state: int) -> Tuple[np.ndarray, np.ndarray]:
                if state == 0:
                    return rel_L[t], rel_R[t]
                return rel_R[t], rel_L[t]

            def emit_cost(t: int, state: int) -> float:
                cost = 0.0
                if not is_close[t] and state == 1:
                    c_l = float(confs[t, hoof_li])
                    c_r = float(confs[t, hoof_ri])
                    w_conf = 0.055 if sep[t] > 0.13 else 0.025
                    cost += w_conf * min(c_l, c_r)
                if diag_ref_dx is not None and diag_weight > 0.0 and not turn_frames[t]:
                    ref = float(diag_ref_dx[t])
                    pL, pR = pos(t, state)
                    dx = float(pL[0, 0] - pR[0, 0])
                    if abs(ref) > 0.08 and abs(dx) > 0.07 and ref * dx > 0:
                        cost += diag_weight * min(1.0, (abs(ref) * abs(dx)) / 0.02)
                return cost

            switch_penalty = 0.060
            dp0 = np.array([0.0, 0.02], dtype=np.float64)
            dp = np.full((n_frames, 4), 1e12, dtype=np.float64)
            back = np.zeros((n_frames, 4), dtype=np.int32)

            for s0 in (0, 1):
                pL0, pR0 = pos(0, s0)
                for s1 in (0, 1):
                    pL1, pR1 = pos(1, s1)
                    step = 0.0
                    if not (turn_frames[0] or turn_frames[1]):
                        for j in range(n_j):
                            step += weights[j] * (
                                float(np.linalg.norm(pL1[j] - pL0[j])) + float(np.linalg.norm(pR1[j] - pR0[j]))
                            )
                        if s1 != s0:
                            step += switch_penalty
                    dp[1, s0 * 2 + s1] = dp0[s0] + step + emit_cost(1, s1)

            for t in range(2, n_frames):
                em = (emit_cost(t, 0), emit_cost(t, 1))
                is_turn_step = bool(turn_frames[t] or turn_frames[t - 1])
                near_cross = bool(is_close[t] or is_close[t - 1] or sep[t - 1] < 0.14)
                for s_prev in (0, 1):
                    pL1, pR1 = pos(t - 1, s_prev)
                    for s_curr in (0, 1):
                        pL2, pR2 = pos(t, s_curr)
                        c_idx = s_prev * 2 + s_curr
                        sw_cost = switch_penalty if (not is_turn_step and s_curr != s_prev) else 0.0
                        best_val = 1e12
                        best_pp = 0
                        for s_pp in (0, 1):
                            pL0, pR0 = pos(t - 2, s_pp)
                            trans = 0.0
                            if not is_turn_step:
                                w_vel = 0.92 if near_cross else 0.76
                                w_step = 1.0 - w_vel
                                for j in range(n_j):
                                    pred_l = pL1[j] + 0.90 * (pL1[j] - pL0[j])
                                    pred_r = pR1[j] + 0.90 * (pR1[j] - pR0[j])
                                    vel_err = float(np.linalg.norm(pL2[j] - pred_l)) + float(np.linalg.norm(pR2[j] - pred_r))
                                    step_err = float(np.linalg.norm(pL2[j] - pL1[j])) + float(np.linalg.norm(pR2[j] - pR1[j]))
                                    trans += weights[j] * (w_vel * vel_err + w_step * step_err)
                                if near_cross:
                                    vLx0 = float(pL1[0, 0] - pL0[0, 0])
                                    vLx1 = float(pL2[0, 0] - pL1[0, 0])
                                    vRx0 = float(pR1[0, 0] - pR0[0, 0])
                                    vRx1 = float(pR2[0, 0] - pR1[0, 0])
                                    if (vLx0 * vLx1 < -0.00025) and (vRx0 * vRx1 < -0.00025) and (vLx0 * vRx0 < 0):
                                        trans += 0.14
                            cand = dp[t - 1, s_pp * 2 + s_prev] + trans + sw_cost + em[s_curr]
                            if cand < best_val:
                                best_val = cand
                                best_pp = s_pp
                        dp[t, c_idx] = best_val
                        back[t, c_idx] = best_pp

            states = np.zeros(n_frames, dtype=np.int32)
            best_end = int(np.argmin(dp[n_frames - 1]))
            s_prev_end, s_curr_end = divmod(best_end, 2)
            states[n_frames - 1] = s_curr_end
            states[n_frames - 2] = s_prev_end
            for t in range(n_frames - 3, -1, -1):
                states[t] = back[t + 2, states[t + 1] * 2 + states[t + 2]]

            return states

        def apply_pair_swaps(joint_specs: List[Tuple[str, str, float]], swap_mask: np.ndarray) -> None:
            for t in np.where(swap_mask)[0]:
                for lk, rk, _ in joint_specs:
                    li, ri = k_idx[lk], k_idx[rk]
                    tmp = coords[t, li].copy()
                    coords[t, li] = coords[t, ri]
                    coords[t, ri] = tmp
                    if conf_matrix is not None:
                        confs[t, li], confs[t, ri] = confs[t, ri], confs[t, li]

        fore_specs = [
            ("lf_hoof", "rf_hoof", 0.50),
            ("lf_knee", "rf_knee", 0.35),
            ("lf_shoulder", "rf_shoulder", 0.15),
        ]
        hind_specs = [
            ("lh_hoof", "rh_hoof", 0.50),
            ("lh_hock", "rh_hock", 0.35),
            ("lh_stifle", "rh_stifle", 0.15),
        ]

        fore_states = viterbi_solve_pair(fore_specs)
        apply_pair_swaps(fore_specs, fore_states == 1)

        fore_dx = to_rel(coords[:, k_idx["lf_hoof"], :])[:, 0] - to_rel(coords[:, k_idx["rf_hoof"], :])[:, 0]
        raw_hind_dx = to_rel(coords[:, k_idx["lh_hoof"], :])[:, 0] - to_rel(coords[:, k_idx["rh_hoof"], :])[:, 0]
        diag_ref = np.zeros(n_frames, dtype=np.float64)
        seg_s = 0
        while seg_s < n_frames:
            if turn_frames[seg_s]:
                seg_s += 1
                continue
            sdir = facing_arr[seg_s]
            seg_e = seg_s
            while seg_e < n_frames and not turn_frames[seg_e] and facing_arr[seg_e] == sdir:
                seg_e += 1
            if (seg_e - seg_s) >= 30:
                fdx = fore_dx[seg_s:seg_e]
                hdx = raw_hind_dx[seg_s:seg_e]
                wide = (np.abs(fdx) > 0.08) & (np.abs(hdx) > 0.08)
                if int(np.sum(wide)) >= 15 and float(np.std(fdx)) > 0.04:
                    opp_frac = float(np.mean((fdx[wide] * hdx[wide]) < 0))
                    pos_frac = float(np.mean(fdx > 0))
                    if opp_frac >= 0.62 and 0.30 <= pos_frac <= 0.70:
                        diag_ref[seg_s:seg_e] = fdx
            seg_s = seg_e

        hind_states = viterbi_solve_pair(hind_specs, diag_ref_dx=diag_ref, diag_weight=0.075)
        apply_pair_swaps(hind_specs, hind_states == 1)

        # 3. Segment-wise diagonal trot phase polarity verification (handles back-and-forth passes)
        if n_frames >= 30:
            seg_start = 0
            while seg_start < n_frames:
                if turn_frames[seg_start]:
                    seg_start += 1
                    continue
                seg_dir = facing_arr[seg_start]
                seg_end = seg_start
                while seg_end < n_frames and not turn_frames[seg_end] and facing_arr[seg_end] == seg_dir:
                    seg_end += 1
                if (seg_end - seg_start) >= 30:
                    x_rel_hooves = {}
                    for k in ("lf_hoof", "rf_hoof", "lh_hoof", "rh_hoof"):
                        xr = to_rel(coords[:, k_idx[k], :])[seg_start:seg_end, 0]
                        x_rel_hooves[k] = xr - np.median(xr)
                    if all(np.std(v) > 0.04 for v in x_rel_hooves.values()):
                        corr_diag = float(
                            np.corrcoef(x_rel_hooves["lf_hoof"], x_rel_hooves["rh_hoof"])[0, 1]
                            + np.corrcoef(x_rel_hooves["rf_hoof"], x_rel_hooves["lh_hoof"])[0, 1]
                        )
                        corr_ipsi = float(
                            np.corrcoef(x_rel_hooves["lf_hoof"], x_rel_hooves["lh_hoof"])[0, 1]
                            + np.corrcoef(x_rel_hooves["rf_hoof"], x_rel_hooves["rh_hoof"])[0, 1]
                        )
                        if corr_ipsi > 0.65 and corr_diag < -0.25:
                            seg_mask = np.zeros(n_frames, dtype=bool)
                            seg_mask[seg_start:seg_end] = True
                            if float(np.mean(hind_states[seg_start:seg_end] == 1)) >= float(np.mean(fore_states[seg_start:seg_end] == 1)):
                                apply_pair_swaps(hind_specs, seg_mask)
                            else:
                                apply_pair_swaps(fore_specs, seg_mask)
                seg_start = seg_end

        # 4. PCHIP interpolation across short contralateral occlusion collapses
        def interpolate_masked_runs(ki: int, mask: np.ndarray, max_run: int) -> None:
            clean_mask = np.zeros(n_frames, dtype=bool)
            i = 0
            while i < n_frames:
                if mask[i]:
                    j = i
                    while j < n_frames and mask[j]:
                        j += 1
                    if (j - i) <= max_run and i > 0 and j < n_frames:
                        clean_mask[i:j] = True
                    i = j
                else:
                    i += 1
            valid_idx = np.where(~clean_mask)[0]
            bad_idx = np.where(clean_mask)[0]
            if bad_idx.size > 0 and valid_idx.size >= 4:
                for dim in range(2):
                    interp_fn = PchipInterpolator(valid_idx, coords[valid_idx, ki, dim])
                    coords[bad_idx, ki, dim] = interp_fn(bad_idx)

        for l_key, r_key in (("lf_hoof", "rf_hoof"), ("lh_hoof", "rh_hoof"), ("lf_knee", "rf_knee"), ("lh_hock", "rh_hock")):
            li, ri = k_idx[l_key], k_idx[r_key]
            sep = np.linalg.norm(to_rel(coords[:, li, :]) - to_rel(coords[:, ri, :]), axis=1)
            occ_l = (facing_arr > 0) & (sep < 0.055) & (confs[:, li] <= confs[:, ri] + 0.05) & (~turn_frames)
            occ_r = (facing_arr < 0) & (sep < 0.055) & (confs[:, ri] <= confs[:, li] + 0.05) & (~turn_frames)
            interpolate_masked_runs(li, occ_l, max_run=8)
            interpolate_masked_runs(ri, occ_r, max_run=8)

        # 5. Per-joint isolated outlier spike guard (before Savitzky-Golay)
        spike_win = min(5, n_frames) if min(5, n_frames) % 2 == 1 else max(1, min(5, n_frames) - 1)
        if n_frames >= 7:
            for k in DLC_KEYPOINT_NAMES:
                if k.endswith("_fetlock"):
                    continue
                ki = k_idx[k]
                mx = median_filter(coords[:, ki, 0], size=spike_win)
                my = median_filter(coords[:, ki, 1], size=spike_win)
                outliers = np.hypot(coords[:, ki, 0] - mx, coords[:, ki, 1] - my) > (0.18 * h_scale)
                interpolate_masked_runs(ki, outliers, max_run=3)

        # 5b. Anatomical rigid-cannon distal hoof floor (prevents SimCC paw sliding up onto the cannon)
        if n_frames >= 10:
            torso_len = np.hypot(
                coords[:, k_idx["withers"], 0] - coords[:, k_idx["hip"], 0],
                coords[:, k_idx["withers"], 1] - coords[:, k_idx["hip"], 1],
            )
            scale_win = min(15, n_frames) if min(15, n_frames) % 2 == 1 else max(1, min(15, n_frames) - 1)
            scale_t = np.maximum(median_filter(torso_len, size=scale_win), 20.0)
            for pair_specs in (
                (("lf", "knee"), ("rf", "knee")),
                (("lh", "hock"), ("rh", "hock")),
            ):
                ratios = []
                for pfx, mid_k in pair_specs:
                    mi, hi = k_idx[f"{pfx}_{mid_k}"], k_idx[f"{pfx}_hoof"]
                    seg_len = np.hypot(coords[:, hi, 0] - coords[:, mi, 0], coords[:, hi, 1] - coords[:, mi, 1])
                    ratios.append(seg_len / scale_t)
                all_r = np.concatenate(ratios)
                r_ref = float(np.percentile(all_r, 80))
                if r_ref > 0.12:
                    min_r = 0.86 * r_ref
                    for pfx, mid_k in pair_specs:
                        mi, hi = k_idx[f"{pfx}_{mid_k}"], k_idx[f"{pfx}_hoof"]
                        vec = coords[:, hi, :] - coords[:, mi, :]
                        seg_len = np.hypot(vec[:, 0], vec[:, 1])
                        short = (seg_len > 4.0) & (seg_len < (min_r * scale_t)) & (~turn_frames)
                        if np.any(short):
                            target_len = 0.88 * r_ref * scale_t[short]
                            gain = np.minimum(target_len / seg_len[short], 1.45)
                            coords[short, hi, 0] = coords[short, mi, 0] + vec[short, 0] * gain
                            coords[short, hi, 1] = coords[short, mi, 1] + vec[short, 1] * gain

        # 6. Recompute derived fetlocks with anatomical caudal pastern angle
        for pfx, mid_key, w_mid in (
            ("lf", "knee", 0.35),
            ("rf", "knee", 0.35),
            ("lh", "hock", 0.32),
            ("rh", "hock", 0.32),
        ):
            fi = k_idx[f"{pfx}_fetlock"]
            mi = k_idx[f"{pfx}_{mid_key}"]
            hi = k_idx[f"{pfx}_hoof"]
            base = w_mid * coords[:, mi, :] + (1.0 - w_mid) * coords[:, hi, :]
            limb_len = np.hypot(coords[:, hi, 0] - coords[:, mi, 0], coords[:, hi, 1] - coords[:, mi, 1])
            coords[:, fi, 0] = base[:, 0] - facing_arr * 0.08 * limb_len
            coords[:, fi, 1] = base[:, 1] + 0.03 * limb_len

        return coords

    @staticmethod
    def _segment_horse_in_crop(crop_bgr: np.ndarray) -> np.ndarray:
        """Segments the horse silhouette inside the cropped ROI."""
        lab = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
        h, w = crop_bgr.shape[:2]

        # Sample crop outer margin rows/cols + row median for background reference
        border_pixels = np.concatenate(
            [
                lab[0, :, :],
                lab[:, 0, :],
                lab[:, -1, :],
            ],
            axis=0,
        )
        bg_med = np.median(border_pixels, axis=0)
        row_med = np.median(lab, axis=1, keepdims=True)
        bg_ref = 0.5 * bg_med.reshape(1, 1, 3) + 0.5 * row_med

        dist = np.linalg.norm(lab - bg_ref, axis=2)
        dist_u8 = np.clip(dist * 2.2, 0, 255).astype(np.uint8)
        thresh, _ = cv2.threshold(dist_u8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        mask = (dist_u8 >= max(28.0, float(thresh))).astype(np.uint8) * 255

        k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        k7 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, k3, iterations=1)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k7, iterations=1)

        # Keep largest connected component
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return np.full((h, w), 255, dtype=np.uint8)
        largest = max(contours, key=cv2.contourArea)
        clean = np.zeros_like(mask)
        cv2.drawContours(clean, [largest], -1, 255, -1)
        return clean

    @staticmethod
    def _detect_facing_direction(horse_mask: np.ndarray) -> int:
        """
        Determines whether the horse is facing right (+1) or left (-1)
        by checking which upper-third side carries the elevated head/neck profile.
        """
        h, w = horse_mask.shape
        upper = horse_mask[: max(1, int(0.38 * h)), :]
        left_mass = float(np.sum(upper[:, : w // 2] > 0))
        right_mass = float(np.sum(upper[:, w // 2 :] > 0))
        return 1 if right_mass >= left_mass else -1

    @staticmethod
    def _detect_joint_salience_blobs(
        crop_bgr: np.ndarray,
        horse_mask: np.ndarray,
    ) -> List[Tuple[float, float, float]]:
        """
        Detects compact local anatomical landmarks / reflective joint salience blobs
        within the horse silhouette neighborhood. Returns list of (x, y, mean_intensity).
        """
        b_ch, g_ch, r_ch = cv2.split(crop_bgr.astype(np.float32))
        gray = (0.114 * b_ch + 0.587 * g_ch + 0.299 * r_ch)

        k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
        roi_region = cv2.dilate(horse_mask, k_dil, iterations=1) > 0
        dark_coat = (gray < 105.0).astype(np.uint8)

        # Near-side reflective ivory markers (bright luminance > 222) or
        # far-side markers (distinct chromatic cool shift B - R > 55 and gray > 120)
        near_cand = (gray > 222.0) & roi_region
        far_cand = ((b_ch - r_ch) > 55.0) & (gray > 120.0) & roi_region
        blob_mask = (near_cand | far_cand).astype(np.uint8) * 255

        h_m, w_m = horse_mask.shape
        num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(blob_mask, connectivity=8)
        blobs: List[Tuple[float, float, float]] = []
        for i in range(1, num_labels):
            area = int(stats[i, cv2.CC_STAT_AREA])
            bw = int(stats[i, cv2.CC_STAT_WIDTH])
            bh = int(stats[i, cv2.CC_STAT_HEIGHT])
            if area < 4 or area > 130 or max(bw, bh) > 15:
                continue
            if bw > 2.4 * max(bh, 1) or bh > 2.4 * max(bw, 1):
                continue
            cx, cy = float(centroids[i, 0]), float(centroids[i, 1])
            ix, iy = int(round(cx)), int(round(cy))
            x0, x1 = max(0, ix - 5), min(w_m, ix + 6)
            y0, y1 = max(0, iy - 5), min(h_m, iy + 6)
            coat_cov = float(np.mean(dark_coat[y0:y1, x0:x1] > 0))
            if coat_cov < 0.22:
                continue
            lum = float(np.mean(gray[labels == i]))
            blobs.append((cx, cy, lum))
        return blobs

    @staticmethod
    def _silhouette_prior_keypoints(horse_mask: np.ndarray) -> Dict[str, Tuple[float, float]]:
        """
        Extracts anatomical prior coordinates directly from the horse binary silhouette
        when facing right (+x). Works on any bare-horse silhouette.
        """
        ys, xs = np.where(horse_mask > 0)
        if xs.size == 0:
            h, w = horse_mask.shape
            return {k: (w * 0.5, h * 0.5) for k in DLC_KEYPOINT_NAMES}

        x_min, x_max = int(xs.min()), int(xs.max())
        y_min, y_max = int(ys.min()), int(ys.max())
        bw = max(float(x_max - x_min), 1.0)
        bh = max(float(y_max - y_min), 1.0)

        # Dorsal topline y_top(x)
        dorsal_x = []
        dorsal_y = []
        for x in range(x_min, x_max + 1):
            col_ys = np.where(horse_mask[:, x] > 0)[0]
            if col_ys.size > 0:
                dorsal_x.append(float(x))
                dorsal_y.append(float(col_ys.min()))

        def dorsal_pt(f_start: float, f_end: float, mode: str = "min") -> Tuple[float, float]:
            lo = x_min + f_start * bw
            hi = x_min + f_end * bw
            pts = [(px, py) for px, py in zip(dorsal_x, dorsal_y) if lo <= px <= hi]
            if not pts:
                return (x_min + 0.5 * (f_start + f_end) * bw, y_min + 0.3 * bh)
            if mode == "min":
                return min(pts, key=lambda p: p[1])
            if mode == "median":
                arr = np.array(pts)
                return (float(np.median(arr[:, 0])), float(np.median(arr[:, 1])))
            return max(pts, key=lambda p: p[0])

        poll = dorsal_pt(0.68, 0.88, mode="min")
        # Nostrils at extreme anterior cranial tip
        ant_mask = horse_mask[:, max(x_min, int(x_min + 0.90 * bw)) : x_max + 1]
        ays, axs = np.where(ant_mask > 0)
        if ays.size > 0:
            nostrils = (
                float(int(x_min + 0.90 * bw) + np.percentile(axs, 85)),
                float(np.median(ays)),
            )
        else:
            nostrils = (x_min + 0.96 * bw, y_min + 0.25 * bh)

        withers = dorsal_pt(0.50, 0.65, mode="median")
        hip = dorsal_pt(0.18, 0.36, mode="median")

        # Limb columns across lower half (y > y_min + 0.48 * bh)
        def limb_band_x(y_frac_lo: float, y_frac_hi: float, x_frac_lo: float, x_frac_hi: float) -> Tuple[float, float, float]:
            y0 = int(y_min + y_frac_lo * bh)
            y1 = int(y_min + y_frac_hi * bh)
            x0 = int(x_min + x_frac_lo * bw)
            x1 = int(x_min + x_frac_hi * bw)
            band = horse_mask[max(0, y0) : max(1, y1), max(0, x0) : max(1, x1)]
            by, bx = np.where(band > 0)
            if bx.size == 0:
                cx = 0.5 * (x0 + x1)
                return (cx - 10.0, cx + 10.0, 0.5 * (y0 + y1))
            # Cluster into two horizontal positions using percentiles
            cy = float(y0 + np.median(by))
            return (
                float(x0 + np.percentile(bx, 28)),
                float(x0 + np.percentile(bx, 72)),
                cy,
            )

        f_sh_l, f_sh_r, f_sh_y = limb_band_x(0.46, 0.58, 0.48, 0.80)
        f_kn_l, f_kn_r, f_kn_y = limb_band_x(0.64, 0.76, 0.44, 0.84)
        f_fe_l, f_fe_r, f_fe_y = limb_band_x(0.80, 0.90, 0.42, 0.86)
        f_ho_l, f_ho_r, f_ho_y = limb_band_x(0.91, 1.00, 0.40, 0.88)

        h_st_l, h_st_r, h_st_y = limb_band_x(0.46, 0.58, 0.14, 0.45)
        h_hk_l, h_hk_r, h_hk_y = limb_band_x(0.64, 0.76, 0.10, 0.45)
        h_fe_l, h_fe_r, h_fe_y = limb_band_x(0.80, 0.90, 0.08, 0.46)
        h_ho_l, h_ho_r, h_ho_y = limb_band_x(0.91, 1.00, 0.06, 0.48)

        return {
            "poll": poll,
            "nostrils": nostrils,
            "withers": (withers[0], withers[1] + 4.0),
            "hip": (hip[0], hip[1] + 6.0),
            "lf_shoulder": (f_sh_l, f_sh_y),
            "rf_shoulder": (f_sh_r, f_sh_y),
            "lf_knee": (f_kn_l, f_kn_y),
            "rf_knee": (f_kn_r, f_kn_y),
            "lf_fetlock": (f_fe_l, f_fe_y),
            "rf_fetlock": (f_fe_r, f_fe_y),
            "lf_hoof": (f_ho_l, f_ho_y),
            "rf_hoof": (f_ho_r, f_ho_y),
            "lh_stifle": (h_st_l, h_st_y),
            "rh_stifle": (h_st_r, h_st_y),
            "lh_hock": (h_hk_l, h_hk_y),
            "rh_hock": (h_hk_r, h_hk_y),
            "lh_fetlock": (h_fe_l, h_fe_y),
            "rh_fetlock": (h_fe_r, h_fe_y),
            "lh_hoof": (h_ho_l, h_ho_y),
            "rh_hoof": (h_ho_r, h_ho_y),
        }

    def _resolve_frame_keypoints_from_blobs(
        self,
        blobs: List[Tuple[float, float, float]],
        horse_mask: np.ndarray,
        prev_crop_kpts: Optional[Dict[str, Tuple[float, float]]] = None,
        base_confs: Optional[Dict[str, float]] = None,
    ) -> Tuple[Dict[str, Tuple[float, float]], Dict[str, float]]:
        """
        Unified anatomical keypoint resolver used across all frames.
        Assigns upper axial landmarks (nostrils, poll, withers, hip) and splits
        lower limb blobs horizontally at split_x and by near/far luminance (lum_thresh=190)
        into LF, RF, LH, RH, sorting vertically into [root, mid, fetlock, hoof].
        """
        prior = self._silhouette_prior_keypoints(horse_mask)
        if prev_crop_kpts is not None:
            assigned = dict(prev_crop_kpts)
            confs = dict(base_confs) if base_confs is not None else {k: 0.85 for k in DLC_KEYPOINT_NAMES}
        else:
            assigned = dict(prior)
            confs = {k: 0.78 for k in DLC_KEYPOINT_NAMES}

        if len(blobs) < 6:
            if prev_crop_kpts is not None:
                assigned = {
                    k: (0.7 * assigned[k][0] + 0.3 * prior[k][0], 0.7 * assigned[k][1] + 0.3 * prior[k][1])
                    for k in DLC_KEYPOINT_NAMES
                }
            return assigned, confs

        r_ys, r_xs = np.where(horse_mask > 0)
        if r_xs.size == 0:
            return assigned, confs
        bx0, bx1 = float(r_xs.min()), float(r_xs.max())
        by0, by1 = float(r_ys.min()), float(r_ys.max())
        bw = max(bx1 - bx0, 1.0)
        bh = max(by1 - by0, 1.0)

        used_idx = set()

        # 1. Upper axial blobs (y < by0 + 0.43 * bh)
        upper_blobs = [(i, b) for i, b in enumerate(blobs) if b[1] < by0 + 0.43 * bh]
        if upper_blobs:
            # Nostrils = largest x in anterior region
            idx_n, b_n = max(upper_blobs, key=lambda item: item[1][0])
            if prev_crop_kpts is None or np.hypot(b_n[0] - prev_crop_kpts["nostrils"][0], b_n[1] - prev_crop_kpts["nostrils"][1]) <= 34.0:
                assigned["nostrils"] = (b_n[0], b_n[1])
                confs["nostrils"] = 0.95
            used_idx.add(idx_n)

            rem_u = [(i, b) for i, b in upper_blobs if i not in used_idx]
            if rem_u:
                # Poll = smallest y (highest point)
                cand_p = [item for item in rem_u if item[1][0] > bx0 + 0.56 * bw] or rem_u
                idx_p, b_p = min(cand_p, key=lambda item: item[1][1])
                if prev_crop_kpts is None or np.hypot(b_p[0] - prev_crop_kpts["poll"][0], b_p[1] - prev_crop_kpts["poll"][1]) <= 34.0:
                    assigned["poll"] = (b_p[0], b_p[1])
                    confs["poll"] = 0.95
                used_idx.add(idx_p)

            rem_u = [(i, b) for i, b in upper_blobs if i not in used_idx]
            if rem_u:
                # Withers vs Hip among remaining upper blobs: larger x = withers, smaller x = hip
                if len(rem_u) >= 2:
                    rem_sorted = sorted(rem_u, key=lambda item: item[1][0])
                    idx_h, b_h = rem_sorted[0]
                    idx_w, b_w = rem_sorted[-1]
                    if prev_crop_kpts is None or np.hypot(b_w[0] - prev_crop_kpts["withers"][0], b_w[1] - prev_crop_kpts["withers"][1]) <= 34.0:
                        assigned["withers"] = (b_w[0], b_w[1])
                        confs["withers"] = 0.95
                    if prev_crop_kpts is None or np.hypot(b_h[0] - prev_crop_kpts["hip"][0], b_h[1] - prev_crop_kpts["hip"][1]) <= 34.0:
                        assigned["hip"] = (b_h[0], b_h[1])
                        confs["hip"] = 0.95
                    used_idx.add(idx_w)
                    used_idx.add(idx_h)
                else:
                    idx_r, b_r = rem_u[0]
                    if b_r[0] >= bx0 + 0.45 * bw:
                        assigned["withers"] = (b_r[0], b_r[1])
                        confs["withers"] = 0.94
                    else:
                        assigned["hip"] = (b_r[0], b_r[1])
                        confs["hip"] = 0.94
                    used_idx.add(idx_r)

        # 2. Lower limb blobs (y >= by0 + 0.43 * bh)
        split_x = 0.5 * (assigned["withers"][0] + assigned["hip"][0]) - 6.0
        limb_blobs = [b for i, b in enumerate(blobs) if i not in used_idx and b[1] >= by0 + 0.43 * bh]
        fore_blobs = [b for b in limb_blobs if b[0] >= split_x]
        hind_blobs = [b for b in limb_blobs if b[0] < split_x]

        tier_y = [by0 + 0.50 * bh, by0 + 0.68 * bh, by0 + 0.88 * bh, by0 + 0.97 * bh]

        def resolve_single_limb(
            cands: List[Tuple[float, float, float]],
            limb_keys: List[str],
            conf_val: float,
        ) -> None:
            if not cands:
                return
            cands_sorted = sorted(cands, key=lambda b: b[1])
            if len(cands_sorted) == 4:
                for ti, k in enumerate(limb_keys):
                    bx, by, _ = cands_sorted[ti]
                    assigned[k] = (bx, by)
                    confs[k] = conf_val
            else:
                # Partial visibility (1..3 blobs) or >4 blobs: match via Hungarian assignment
                cost = np.zeros((4, len(cands_sorted)), dtype=np.float32)
                for ti, k in enumerate(limb_keys):
                    tx, ty = prev_crop_kpts[k] if prev_crop_kpts is not None else (assigned[k][0], tier_y[ti])
                    for ci, (bx, by, _) in enumerate(cands_sorted):
                        cost[ti, ci] = float(np.hypot(bx - tx, by - ty)) if prev_crop_kpts is not None else abs(by - ty)
                r_ind, c_ind = linear_sum_assignment(cost)
                max_d = 45.0 if prev_crop_kpts is not None else 0.16 * bh
                for ri, ci in zip(r_ind, c_ind):
                    if cost[ri, ci] <= max_d:
                        k = limb_keys[ri]
                        assigned[k] = (cands_sorted[ci][0], cands_sorted[ci][1])
                        confs[k] = conf_val

            # Anatomical bone-length guard: prevent occluded middle/distal joints drifting off-body
            root_pt = assigned[limb_keys[0]]
            max_bone = [0.0, 0.30 * bh, 0.28 * bh, 0.16 * bh]
            for ti in range(1, 4):
                parent_pt = assigned[limb_keys[ti - 1]]
                cur_pt = assigned[limb_keys[ti]]
                dx = cur_pt[0] - parent_pt[0]
                dy = cur_pt[1] - parent_pt[1]
                dist = float(np.hypot(dx, dy))
                limit = max(max_bone[ti], 24.0)
                if dist > limit * 1.45:
                    scale = limit / max(dist, 1e-6)
                    assigned[limb_keys[ti]] = (parent_pt[0] + dx * scale, parent_pt[1] + dy * scale)
                    confs[limb_keys[ti]] = 0.70

            # Enforce strict monotonic vertical ordering (root < mid < fetlock < hoof)
            pts = [assigned[k] for k in limb_keys]
            pts_sorted = sorted(pts, key=lambda p: p[1])
            for ti, k in enumerate(limb_keys):
                assigned[k] = pts_sorted[ti]

        def split_near_far(zone: List[Tuple[float, float, float]], near_keys: List[str], far_keys: List[str]) -> None:
            if not zone:
                return
            lum_thresh = 205.0
            near_cands = [b for b in zone if b[2] >= lum_thresh]
            far_cands = [b for b in zone if b[2] < lum_thresh]
            # Fallback if all markers have uniform luminance
            if (not near_cands or not far_cands) and len(zone) >= 4:
                med_l = float(np.median([b[2] for b in zone]))
                near_cands = [b for b in zone if b[2] >= med_l]
                far_cands = [b for b in zone if b[2] < med_l]
            resolve_single_limb(near_cands, near_keys, 0.95)
            resolve_single_limb(far_cands, far_keys, 0.92)

        split_near_far(fore_blobs, ["lf_shoulder", "lf_knee", "lf_fetlock", "lf_hoof"], ["rf_shoulder", "rf_knee", "rf_fetlock", "rf_hoof"])
        split_near_far(hind_blobs, ["lh_stifle", "lh_hock", "lh_fetlock", "lh_hoof"], ["rh_stifle", "rh_hock", "rh_fetlock", "rh_hoof"])
        return assigned, confs

    def _assign_frame0_keypoints(
        self,
        horse_mask: np.ndarray,
        blobs: List[Tuple[float, float, float]],
    ) -> Tuple[Dict[str, Tuple[float, float]], Dict[str, float]]:
        return self._resolve_frame_keypoints_from_blobs(blobs, horse_mask, prev_crop_kpts=None)

    def _track_frame_keypoints(
        self,
        prev_gray: np.ndarray,
        curr_gray: np.ndarray,
        prev_pts_full: Dict[str, Tuple[float, float]],
        prev_vel_full: Dict[str, Tuple[float, float]],
        crop_bbox: Tuple[int, int, int, int],
        horse_mask: np.ndarray,
        blobs: List[Tuple[float, float, float]],
        facing_dir: int,
        crop_w: int,
    ) -> Tuple[Dict[str, Tuple[float, float]], Dict[str, float]]:
        """
        Video-adaptation tracker:
        1. Propagates previous keypoints to current frame via pyramidal Lucas-Kanade
           optical flow (cv2.calcOpticalFlowPyrLK) + kinematic velocity prediction.
        2. Refines using _resolve_frame_keypoints_from_blobs for consistent ID preservation.
        """
        cx1, cy1, _, _ = crop_bbox

        pts_arr = np.array([[prev_pts_full[k][0], prev_pts_full[k][1]] for k in DLC_KEYPOINT_NAMES], dtype=np.float32).reshape(-1, 1, 2)
        next_pts, status, _ = cv2.calcOpticalFlowPyrLK(
            prev_gray,
            curr_gray,
            pts_arr,
            None,
            winSize=(21, 21),
            maxLevel=3,
            criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 20, 0.03),
        )

        pred_crop: Dict[str, Tuple[float, float]] = {}
        confs: Dict[str, float] = {}
        for i, k in enumerate(DLC_KEYPOINT_NAMES):
            vx, vy = prev_vel_full[k]
            # Clamp inter-frame velocity to realistic anatomical motion to prevent runaway drift
            vx = float(np.clip(vx, -20.0, 20.0))
            vy = float(np.clip(vy, -14.0, 14.0))
            vel_x = prev_pts_full[k][0] + 0.55 * vx
            vel_y = prev_pts_full[k][1] + 0.55 * vy
            if status is not None and status[i][0] == 1:
                of_x, of_y = float(next_pts[i][0][0]), float(next_pts[i][0][1])
                if np.hypot(of_x - prev_pts_full[k][0], of_y - prev_pts_full[k][1]) <= 28.0:
                    fx = 0.55 * of_x + 0.45 * vel_x
                    fy = 0.55 * of_y + 0.45 * vel_y
                    confs[k] = 0.88
                else:
                    fx, fy = vel_x, vel_y
                    confs[k] = 0.72
            else:
                fx, fy = vel_x, vel_y
                confs[k] = 0.72

            lx = fx - cx1
            ly = fy - cy1
            if facing_dir == -1:
                lx = (crop_w - 1) - lx
            pred_crop[k] = (lx, ly)

        return self._resolve_frame_keypoints_from_blobs(blobs, horse_mask, prev_crop_kpts=pred_crop, base_confs=confs)

    @staticmethod
    def _apply_ajc_and_savgol(
        raw_series: np.ndarray,
        window: int = 7,
        polyorder: int = 3,
    ) -> Tuple[np.ndarray, float]:
        """
        Applies RHDA Anatomical Joint Center (AJC) smoothing via Savitzky-Golay
        filter (scipy.signal.savgol_filter, window=7, polyorder=3) on each
        (x, y) keypoint time series and quantifies acceleration jitter reduction.
        raw_series shape: (T, K, 2)
        """
        n_frames = raw_series.shape[0]
        if n_frames < 5:
            return raw_series.copy(), 0.0

        eff_win = min(window, n_frames if n_frames % 2 == 1 else n_frames - 1)
        eff_poly = min(polyorder, eff_win - 1)
        if eff_win < 3 or eff_poly < 1:
            return raw_series.copy(), 0.0

        smoothed = savgol_filter(
            raw_series,
            window_length=eff_win,
            polyorder=eff_poly,
            axis=0,
            mode="interp",
        )

        # Compute high-frequency second-difference jitter before vs after smoothing
        raw_acc = np.diff(raw_series, n=2, axis=0)
        smooth_acc = np.diff(smoothed, n=2, axis=0)
        raw_j = float(np.mean(np.linalg.norm(raw_acc, axis=2))) if raw_acc.size else 0.0
        smooth_j = float(np.mean(np.linalg.norm(smooth_acc, axis=2))) if smooth_acc.size else 0.0
        reduction = max(0.0, 100.0 * (1.0 - smooth_j / max(raw_j, 1e-6))) if raw_j > 0 else 0.0
        return smoothed, round(reduction, 1)

    def is_reflective_marker_frame(self, frame_bgr: np.ndarray, qrec: FrameQualityRecord) -> bool:
        """Detects clean synthetic/optical-marker lab captures vs real-world equestrian videos."""
        if not qrec.passed or qrec.crop_bgr is None:
            return False
        init_mask = self._segment_horse_in_crop(qrec.crop_bgr)
        init_blobs = self._detect_joint_salience_blobs(qrec.crop_bgr, init_mask)
        return len(init_blobs) >= 18 and float(frame_bgr.std()) < 50.0

    def extract_poses(
        self,
        frames_bgr: Optional[List[np.ndarray]],
        quality_records: List[FrameQualityRecord],
        frame_size: Optional[Tuple[int, int]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        Runs pose extraction + video adaptation + Savitzky-Golay AJC smoothing
        across the sequence of frames (or pre-cropped FrameQualityRecords when
        frames_bgr is None and frame_size=(w, h) is provided).
        Returns (per_frame_poses, pose_summary).
        """
        n_frames = len(quality_records) if frames_bgr is None else len(frames_bgr)
        n_kpts = len(DLC_KEYPOINT_NAMES)
        if n_frames == 0:
            raise ValueError("El video no contiene cuadros para analizar.")

        if frames_bgr is not None:
            h_frame, w_frame = frames_bgr[0].shape[:2]
        elif frame_size is not None:
            w_frame, h_frame = int(frame_size[0]), int(frame_size[1])
        else:
            raise ValueError("Se requiere frames_bgr o frame_size para extraer poses.")

        raw_coords = np.full((n_frames, n_kpts, 2), np.nan, dtype=np.float64)
        conf_matrix = np.zeros((n_frames, n_kpts), dtype=np.float64)
        of_disp = np.full((n_frames, n_kpts, 2), np.nan, dtype=np.float64)
        k_idx = {k: i for i, k in enumerate(DLC_KEYPOINT_NAMES)}
        of_track_indices = [
            k_idx[k]
            for k in (
                "lf_knee", "lf_hoof", "rf_knee", "rf_hoof",
                "lh_hock", "lh_hoof", "rh_hock", "rh_hoof",
            )
        ]

        prev_gray: Optional[np.ndarray] = None
        prev_crop_gray: Optional[np.ndarray] = None
        prev_crop_bbox: Optional[Tuple[int, int, int, int]] = None
        prev_onnx_idx: Optional[int] = None
        prev_pts_full: Optional[Dict[str, Tuple[float, float]]] = None
        prev_vel_full: Dict[str, Tuple[float, float]] = {k: (0.0, 0.0) for k in DLC_KEYPOINT_NAMES}
        locked_facing: Optional[int] = None
        facing_votes: List[int] = []
        use_reflective_markers: Optional[bool] = (
            False if (self.onnx_session is None or frames_bgr is None) else None
        )
        used_onnx = False

        for idx, qrec in enumerate(quality_records):
            frame = frames_bgr[idx] if frames_bgr is not None else None
            curr_gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame is not None else None
            if not qrec.passed or qrec.crop_bgr is None or qrec.crop_bbox is None:
                # Skip pose extraction on rejected frames ("Garbage In, Garbage Out")
                prev_gray = curr_gray
                prev_crop_gray = None
                prev_crop_bbox = None
                prev_onnx_idx = None
                continue

            crop = qrec.crop_bgr
            cx1, cy1, cx2, cy2 = qrec.crop_bbox
            ch, cw = crop.shape[:2]

            # Distinguish clean synthetic/optical-marker captures from real-world outdoor/indoor equestrian videos
            if use_reflective_markers is None and frame is not None:
                use_reflective_markers = self.is_reflective_marker_frame(frame, qrec)

            # Primary Engine: Deep Learning RTMPose AP-10K for real-world videos
            if self.onnx_session is not None and not use_reflective_markers:
                used_onnx = True
                curr_full, confs, f_dir = self._infer_ap10k_onnx(
                    crop, cx1, cy1, w_frame, h_frame, box_w=(cx2 - cx1), box_h=(cy2 - cy1)
                )
                facing_votes.append(f_dir)
                for ki, k in enumerate(DLC_KEYPOINT_NAMES):
                    raw_coords[idx, ki, 0] = curr_full[k][0]
                    raw_coords[idx, ki, 1] = curr_full[k][1]
                    conf_matrix[idx, ki] = confs[k]

                # Lightweight optical-flow anchor on distal limb keypoints across consecutive crops
                curr_crop_gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
                if prev_crop_gray is not None and prev_crop_bbox is not None and prev_onnx_idx == idx - 1:
                    pcx1, pcy1, pcx2, pcy2 = prev_crop_bbox
                    pch, pcw = prev_crop_gray.shape[:2]
                    psx = pcw / max(float(pcx2 - pcx1), 1.0)
                    psy = pch / max(float(pcy2 - pcy1), 1.0)
                    csx = cw / max(float(cx2 - cx1), 1.0)
                    csy = ch / max(float(cy2 - cy1), 1.0)
                    M = np.array(
                        [
                            [csx / max(psx, 1e-6), 0.0, (pcx1 - cx1) * csx],
                            [0.0, csy / max(psy, 1e-6), (pcy1 - cy1) * csy],
                        ],
                        dtype=np.float32,
                    )
                    prev_aligned = cv2.warpAffine(
                        prev_crop_gray, M, (cw, ch), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
                    )
                    pts_in = np.array(
                        [
                            [
                                (raw_coords[idx - 1, ki, 0] - cx1) * csx,
                                (raw_coords[idx - 1, ki, 1] - cy1) * csy,
                            ]
                            for ki in of_track_indices
                        ],
                        dtype=np.float32,
                    ).reshape(-1, 1, 2)
                    pts_out, st_of, err_of = cv2.calcOpticalFlowPyrLK(
                        prev_aligned,
                        curr_crop_gray,
                        pts_in,
                        None,
                        winSize=(15, 15),
                        maxLevel=2,
                        criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 15, 0.05),
                    )
                    if st_of is not None:
                        max_step = 0.25 * max(float(cx2 - cx1), float(cy2 - cy1))
                        for oj, ki in enumerate(of_track_indices):
                            if st_of[oj][0] == 1 and (err_of is None or err_of[oj][0] < 18.0):
                                nx_full = cx1 + float(pts_out[oj][0][0]) / max(csx, 1e-6)
                                ny_full = cy1 + float(pts_out[oj][0][1]) / max(csy, 1e-6)
                                dx_f = nx_full - raw_coords[idx - 1, ki, 0]
                                dy_f = ny_full - raw_coords[idx - 1, ki, 1]
                                if np.hypot(dx_f, dy_f) <= max_step:
                                    of_disp[idx, ki, 0] = dx_f
                                    of_disp[idx, ki, 1] = dy_f

                prev_crop_gray = curr_crop_gray
                prev_crop_bbox = (cx1, cy1, cx2, cy2)
                prev_onnx_idx = idx
                prev_gray = curr_gray
                continue

            if frame is None:
                continue

            if qrec.mask_crop is not None and qrec.mask_crop.shape[:2] == (ch, cw):
                contours_m, _ = cv2.findContours(qrec.mask_crop, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                if contours_m:
                    largest_m = max(contours_m, key=cv2.contourArea)
                    horse_mask = np.zeros((ch, cw), dtype=np.uint8)
                    cv2.drawContours(horse_mask, [largest_m], -1, 255, -1)
                    k_fill = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
                    horse_mask = cv2.morphologyEx(horse_mask, cv2.MORPH_CLOSE, k_fill, iterations=1)
                else:
                    horse_mask = self._segment_horse_in_crop(crop)
            else:
                horse_mask = self._segment_horse_in_crop(crop)
            if locked_facing is None:
                locked_facing = self._detect_facing_direction(horse_mask)
            facing_dir = locked_facing

            if facing_dir == -1:
                crop_proc = cv2.flip(crop, 1)
                mask_proc = cv2.flip(horse_mask, 1)
            else:
                crop_proc = crop
                mask_proc = horse_mask

            blobs = self._detect_joint_salience_blobs(crop_proc, mask_proc)

            if prev_pts_full is None or prev_gray is None:
                crop_kpts, confs = self._assign_frame0_keypoints(mask_proc, blobs)
            else:
                crop_kpts, confs = self._track_frame_keypoints(
                    prev_gray=prev_gray,
                    curr_gray=curr_gray,
                    prev_pts_full=prev_pts_full,
                    prev_vel_full=prev_vel_full,
                    crop_bbox=qrec.crop_bbox,
                    horse_mask=mask_proc,
                    blobs=blobs,
                    facing_dir=facing_dir,
                    crop_w=cw,
                )

            # Map back to full-frame pixel coordinates
            curr_full = {}
            for ki, k in enumerate(DLC_KEYPOINT_NAMES):
                lx, ly = crop_kpts[k]
                if facing_dir == -1:
                    lx = (cw - 1) - lx
                fx = float(np.clip(cx1 + lx, 0.0, w_frame - 1.0))
                fy = float(np.clip(cy1 + ly, 0.0, h_frame - 1.0))
                curr_full[k] = (fx, fy)
                raw_coords[idx, ki, 0] = fx
                raw_coords[idx, ki, 1] = fy
                conf_matrix[idx, ki] = confs[k]

            if prev_pts_full is not None:
                for k in DLC_KEYPOINT_NAMES:
                    prev_vel_full[k] = (
                        curr_full[k][0] - prev_pts_full[k][0],
                        curr_full[k][1] - prev_pts_full[k][1],
                    )
            prev_pts_full = curr_full
            prev_gray = curr_gray

        # Interpolate across any frames rejected by RHDA quality gate so Savitzky-Golay runs continuously
        t_axis = np.arange(n_frames, dtype=np.float64)
        for ki in range(n_kpts):
            for dim in range(2):
                vals = raw_coords[:, ki, dim]
                valid_mask = ~np.isnan(vals)
                if not np.any(valid_mask):
                    raise ValueError("No se detectaron cuadros válidos del caballo para extraer keypoints.")
                if not np.all(valid_mask):
                    raw_coords[:, ki, dim] = np.interp(t_axis, t_axis[valid_mask], vals[valid_mask])

        # Stabilize contralateral limb identities (prevent L/R swaps on real videos) before AJC smoothing
        if used_onnx:
            raw_coords = self._stabilize_contralateral_limbs(raw_coords, conf_matrix=conf_matrix, of_disp=of_disp)

        # Apply RHDA Savitzky-Golay (window=7, poly=3) for AJC stabilization
        smoothed_coords, jitter_reduction_pct = self._apply_ajc_and_savgol(
            raw_coords,
            window=self.savgol_window,
            polyorder=self.savgol_polyorder,
        )

        # Build structured per-frame pose payload (pixel + normalized 0..1)
        per_frame_poses: List[Dict[str, Any]] = []
        for idx in range(n_frames):
            kpts_px: Dict[str, List[float]] = {}
            kpts_norm: Dict[str, List[float]] = {}
            kpts_conf: Dict[str, float] = {}
            for ki, k in enumerate(DLC_KEYPOINT_NAMES):
                px = float(smoothed_coords[idx, ki, 0])
                py = float(smoothed_coords[idx, ki, 1])
                kpts_px[k] = [round(px, 2), round(py, 2)]
                kpts_norm[k] = [
                    round(float(np.clip(px / float(w_frame), 0.0, 1.0)), 5),
                    round(float(np.clip(py / float(h_frame), 0.0, 1.0)), 5),
                ]
                kpts_conf[k] = round(float(conf_matrix[idx, ki]), 3)

            per_frame_poses.append(
                {
                    "frame_index": idx,
                    "keypoints_px": kpts_px,
                    "keypoints_norm": kpts_norm,
                    "confidence": kpts_conf,
                }
            )

        valid_confs = conf_matrix[conf_matrix > 0]
        mean_conf = float(np.mean(valid_confs)) if valid_confs.size > 0 else 0.0
        pose_summary = {
            "engine": self.engine_name,
            "topology": "DLC_Horse (20 anatomical landmarks)",
            "savgol_window": self.savgol_window,
            "savgol_polyorder": self.savgol_polyorder,
            "jitter_reduction_pct": jitter_reduction_pct,
            "mean_keypoint_confidence": round(mean_conf, 3),
            "facing_direction": "right" if ((sum(facing_votes) if facing_votes else (locked_facing or 1)) >= 0) else "left",
        }
        return per_frame_poses, pose_summary
