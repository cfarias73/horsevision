"""
main.py
HorseVision Biomechanical & Computer Vision FastAPI Server.
Executes the 4-stage sequential equine analysis pipeline:
  1. RHDAQualityGate (YOLOv8 / OpenCV Lateral 90° & Occlusion Gate)
  2. EquinePoseExtractor (SuperAnimal-Quadruped / DLC_Horse + Savitzky-Golay AJC)
  3. DLCKinematicsEngine (Joint Angles, Hoof Derivatives, Stance/Swing ms, Norm Stride)
  4. EquineSymmetryEngine (Head Nod, Pelvic Hike/Drop, SI %, Veterinary Findings)
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import cv2
import httpx
import numpy as np
from fastapi import Body, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from pipeline import (
    DLCKinematicsEngine,
    EquinePoseExtractor,
    EquineSymmetryEngine,
    RHDAQualityGate,
)
from pipeline.pose_extractor import DLC_SKELETON_EDGES
from sample_video_generator import ensure_demo_videos

BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
UPLOADS_DIR = BASE_DIR / "uploads"
MODELS_DIR = BASE_DIR / "models"


def _load_env_file(path: Path):
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


_load_env_file(BASE_DIR / ".env")
_load_env_file(BASE_DIR.parent / ".env")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY", "").strip()

ASSETS_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("horsevision.api")

app = FastAPI(
    title="HorseVision Biomechanical API",
    description="Motor de Visión Artificial y Biomecánica Equina (RHDA + SuperAnimal/DLC_Horse + ElectrifAi)",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize pipeline engines once on server startup
quality_gate = RHDAQualityGate(models_dir=MODELS_DIR)
pose_extractor = EquinePoseExtractor(savgol_window=7, savgol_polyorder=3, models_dir=MODELS_DIR)
kinematics_engine = DLCKinematicsEngine()
symmetry_engine = EquineSymmetryEngine()
DEMO_VIDEOS = ensure_demo_videos(ASSETS_DIR)


def _sanitize_json(obj: Any) -> Any:
    """Recursively converts NumPy scalars/arrays to native Python primitives."""
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return [_sanitize_json(v) for v in obj.tolist()]
    return obj


def _localize_analysis_payload(payload: Dict[str, Any], language: str) -> Dict[str, Any]:
    """Localizes human-readable analysis labels without changing the default Spanish API."""
    if not language.lower().startswith("en"):
        return payload

    limb_names = {
        "LF": "Left Forelimb",
        "RF": "Right Forelimb",
        "LH": "Left Hindlimb",
        "RH": "Right Hindlimb",
    }
    labels = {
        "Simétrico / Óptimo": "Symmetric / Optimal",
        "Simétrico": "Symmetric",
        "Óptimo": "Optimal",
        "Excelente": "Excellent",
        "Asimetría Leve": "Mild Asymmetry",
        "Asimetría Leve (>10%)": "Mild Asymmetry (>10%)",
        "Asimetría Moderada/Alta (>15%)": "Moderate / High Asymmetry (>15%)",
        "Balanceado en par anterior": "Balanced in forelimb pair",
        "Balanceado en par posterior": "Balanced in hindlimb pair",
        "Extremidad con descarga detectada": "Affected limb detected",
        "Contralateral de apoyo compensatorio": "Contralateral compensating limb",
        "Pelvic Hike / Drop": "Pelvic Hike / Drop",
        "Head Nod / Withers Drop": "Head Nod / Withers Drop",
        "Cinemática Global (4 Extremidades)": "Overall Movement (4 Limbs)",
        "Miembros Posteriores (LH vs RH)": "Hindlimbs (LH vs RH)",
        "Miembros Anteriores (LF vs RF)": "Forelimbs (LF vs RF)",
        "Sin extremidad afectada": "No affected limb",
        "Rodilla (Carpo)": "Knee (Carpus)",
        "Corvejón (Tarso)": "Hock (Tarsus)",
        "Mano Izquierda": "Left Forelimb",
        "Mano Derecha": "Right Forelimb",
        "Pata Izquierda": "Left Hindlimb",
        "Pata Derecha": "Right Hindlimb",
    }

    def localize_description(text: str) -> str:
        if not isinstance(text, str):
            return text
        hind = re.match(
            r"Asimetría pélvica del ([\d.]+)% detectada durante el apoyo de (LF|RF|LH|RH) "
            r"\(diferencia Pelvic Hike/Drop de ([\d.]+) mm en grupa y apoyo ([\d.]+) ms\)\. (.*)",
            text,
        )
        if hind:
            severity = hind.group(5)
            if "Supera el umbral veterinario" in severity:
                severity = "Exceeds the 15% threshold; a veterinary assessment of the hindlimb is recommended."
            elif "Supera el umbral leve" in severity:
                severity = "Exceeds the mild threshold (>10%); monitor movement on a circle."
            return (
                f"Hindlimb pelvic asymmetry of {hind.group(1)}% detected during {hind.group(2)} stance "
                f"(Pelvic Hike/Drop difference {hind.group(3)} mm and stance time {hind.group(4)} ms). {severity}"
            )

        fore = re.match(
            r"Asimetría de cabeceo \(Head Nod\) del ([\d.]+)% con diferencia vertical de nuca/cruz de "
            r"([\d.]+) mm durante el apoyo de (LF|RF|LH|RH)\. (.*)",
            text,
        )
        if fore:
            severity = fore.group(4)
            if "Patrón compatible" in severity:
                severity = "Pattern is consistent with secondary forelimb compensation."
            elif "Supera umbral veterinario" in severity:
                severity = "Exceeds the 15% threshold and indicates significant forelimb unloading."
            elif "Supera el umbral leve" in severity:
                severity = "Exceeds the mild threshold (>10%); monitor symmetry on a firm surface."
            return (
                f"Head Nod asymmetry of {fore.group(1)}% with a vertical poll/withers difference of "
                f"{fore.group(2)} mm during {fore.group(3)} stance. {severity}"
            )

        symmetric = re.match(
            r"Simetría anterior del ([\d.]+)% \(Head Nod Δ ([\d.]+) mm\) y simetría posterior del "
            r"([\d.]+)% \(Pelvic Hike Δ ([\d.]+) mm\)\. Ambas diagonales mantienen tiempos de apoyo y "
            r"ángulos articulares consistentes \(≤10% umbral\)\.",
            text,
        )
        if symmetric:
            return (
                f"Forelimb symmetry is {symmetric.group(1)}% (Head Nod Δ {symmetric.group(2)} mm) and "
                f"hindlimb symmetry is {symmetric.group(3)}% (Pelvic Hike Δ {symmetric.group(4)} mm). "
                "Both diagonal pairs show consistent stance times and joint angles (≤10% threshold)."
            )
        return labels.get(text, text)

    for limb, data in (payload.get("limbs") or {}).items():
        if limb in limb_names:
            data["label_es"] = limb_names[limb]
        for key in ("badge_label", "role_note", "joint_name"):
            if isinstance(data.get(key), str):
                data[key] = labels.get(data[key], data[key])

    report = payload.get("symmetry_report") or {}
    for key in ("badge_label",):
        if isinstance(report.get(key), str):
            report[key] = labels.get(report[key], report[key])
    for finding in report.get("findings", []):
        for key in ("region", "metric_name", "affected_limb_name"):
            if isinstance(finding.get(key), str):
                translated = labels.get(finding[key], finding[key])
                if key == "affected_limb_name":
                    for es, en in labels.items():
                        translated = translated.replace(es, en)
                    translated = translated.replace("Pata Izquierda", "Left Hindlimb")
                    translated = translated.replace("Pata Derecha", "Right Hindlimb")
                    translated = translated.replace("Mano Izquierda", "Left Forelimb")
                    translated = translated.replace("Mano Derecha", "Right Forelimb")
                finding[key] = translated
        if isinstance(finding.get("title"), str):
            title = finding["title"]
            title = re.sub(r"^Alerta Moderada/Alta en ", "Moderate / High Asymmetry in ", title)
            title = re.sub(r"^Asimetría Leve en ", "Mild Asymmetry in ", title)
            title = re.sub(r"^Asimetría Moderada/Alta en ", "Moderate / High Asymmetry in ", title)
            for es, en in labels.items():
                title = title.replace(es, en)
            title = title.replace(" en ", " in ").replace("Posible compensación", "Possible compensation")
            finding["title"] = title
        if isinstance(finding.get("description"), str):
            finding["description"] = localize_description(finding["description"])

    return payload


def _ensure_browser_mp4(src_path: Path, dst_path: Path) -> Path:
    """
    Ensures uploaded .mov/.mp4 video is encoded in H.264 yuv420p + faststart,
    and downscales 4K/oversized video to max 960px width so:
    1. Mobile browsers can stream and buffer instantly (< 8MB).
    2. Cloud container RAM stays strictly protected (< 250MB).
    3. Faststart atom is placed at beginning of container for instant streaming.
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src_path),
        "-vf",
        "scale='min(960,iw)':-2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-preset",
        "ultrafast",
        "-crf",
        "26",
        "-r",
        "30",
        "-an",
        str(dst_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=50)
        if proc.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 1000:
            return dst_path
        else:
            logger.warning("ffmpeg transcode non-zero exit: %s", proc.stderr[:300] if proc.stderr else "unknown")
    except Exception as exc:
        logger.warning("ffmpeg transcode skipped (%s); serving original file.", exc)
    return src_path


def _read_video_frames(
    video_path: Path,
    max_frames: int = 300,
    max_dim: int = 640,
) -> tuple[list[np.ndarray], float, int, int]:
    """
    Reads BGR frames, FPS, width, and height directly from video file.
    Guarantees strict memory safety (< 250MB RAM):
    1. Downsamples frames if fps > 35 (e.g. 60fps -> reads every 2nd frame).
    2. Defensively resizes frames so max dimension does not exceed max_dim (640).
    3. Caps total frames at max_frames (300 frames = 10s of trot, ample for gait cycles).
    """
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise HTTPException(status_code=400, detail="No se pudo abrir el archivo de video.")

    raw_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
    if raw_fps <= 1.0 or raw_fps > 240.0:
        raw_fps = 30.0

    orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)

    # Stride sample down to ~30fps if high framerate (e.g. 60fps / 120fps)
    frame_step = max(1, int(round(raw_fps / 30.0)))
    effective_fps = raw_fps / frame_step

    frames: List[np.ndarray] = []
    frame_idx = 0
    while len(frames) < max_frames:
        ret, frame = cap.read()
        if not ret:
            break

        if frame_idx % frame_step == 0:
            fh, fw = frame.shape[:2]
            if max(fh, fw) > max_dim:
                scale = max_dim / float(max(fh, fw))
                new_w = max(1, int(round(fw * scale)))
                new_h = max(1, int(round(fh * scale)))
                frame = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)
            frames.append(frame)

        frame_idx += 1

    cap.release()
    if not frames:
        raise HTTPException(status_code=400, detail="El video no contiene cuadros legibles.")

    disp_w = orig_w or frames[0].shape[1]
    disp_h = orig_h or frames[0].shape[0]
    return frames, effective_fps, disp_w, disp_h


def _extract_quality_and_poses(
    video_path: Path,
    language: str = "es",
    max_frames: int = 300,
    max_dim: int = 1280,
) -> tuple[list, dict, list, dict, float, int, int, int]:
    """
    Streams video frames at high resolution (max_dim=1280) when ONNX pose
    inference is active, cropping bounded <=384px horse ROIs per frame and
    immediately discarding full frames to keep Railway RAM usage low (< 100 MB).
    Falls back to standard buffered 640px processing for synthetic marker clips
    or when ONNX weights are absent.
    """
    if pose_extractor.onnx_session is None:
        frames_bgr, fps, width, height = _read_video_frames(video_path, max_frames=max_frames, max_dim=640)
        total_frames = len(frames_bgr)
        quality_records, quality_summary = quality_gate.process_frames(frames_bgr, fps=fps)
        _raise_if_low_quality(quality_summary, total_frames, language)
        per_frame_poses, pose_summary = pose_extractor.extract_poses(frames_bgr, quality_records)
        return quality_records, quality_summary, per_frame_poses, pose_summary, fps, width, height, total_frames

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise HTTPException(status_code=400, detail="No se pudo abrir el archivo de video.")

    raw_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
    if raw_fps <= 1.0 or raw_fps > 240.0:
        raw_fps = 30.0
    orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)

    frame_step = max(1, int(round(raw_fps / 30.0)))
    effective_fps = raw_fps / frame_step

    quality_records = []
    prev_bbox = None
    ema_bbox = None
    proc_w, proc_h = 0, 0
    frame_idx = 0
    sampled_idx = 0
    checked_synthetic = False

    while sampled_idx < max_frames:
        ret, frame = cap.read()
        if not ret:
            break

        if frame_idx % frame_step == 0:
            fh, fw = frame.shape[:2]
            if max(fh, fw) > max_dim:
                scale = max_dim / float(max(fh, fw))
                new_w = max(1, int(round(fw * scale)))
                new_h = max(1, int(round(fh * scale)))
                frame = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)

            if sampled_idx == 0:
                proc_h, proc_w = frame.shape[:2]

            t_qg0 = time.perf_counter() if sampled_idx == 0 else None
            qrec, prev_bbox, ema_bbox = quality_gate.process_single_frame(
                sampled_idx,
                frame,
                fps=effective_fps,
                prev_bbox=prev_bbox,
                ema_bbox=ema_bbox,
                max_crop_dim=384,
                yolo_stride=3,
            )

            if not checked_synthetic and qrec.passed:
                checked_synthetic = True
                if pose_extractor.is_reflective_marker_frame(frame, qrec):
                    cap.release()
                    frames_bgr, fps, width, height = _read_video_frames(video_path, max_frames=max_frames, max_dim=640)
                    total_frames = len(frames_bgr)
                    quality_records, quality_summary = quality_gate.process_frames(frames_bgr, fps=fps)
                    _raise_if_low_quality(quality_summary, total_frames, language)
                    per_frame_poses, pose_summary = pose_extractor.extract_poses(frames_bgr, quality_records)
                    return quality_records, quality_summary, per_frame_poses, pose_summary, fps, width, height, total_frames

            quality_records.append(qrec)
            sampled_idx += 1

        frame_idx += 1

    cap.release()
    if not quality_records:
        raise HTTPException(status_code=400, detail="El video no contiene cuadros legibles.")

    disp_w = orig_w or proc_w
    disp_h = orig_h or proc_h
    total_frames = len(quality_records)
    quality_summary = quality_gate.summarize_records(quality_records)
    _raise_if_low_quality(quality_summary, total_frames, language)
    logger.info("Stage 1/4 Quality Gate complete: %d/%d valid frames", quality_summary["valid_frames"], total_frames)

    t_pose0 = time.perf_counter()
    per_frame_poses, pose_summary = pose_extractor.extract_poses(
        None,
        quality_records,
        frame_size=(proc_w, proc_h),
    )
    logger.info("Stage 2/4 Pose Extraction complete in %.2fs (%d frames)", time.perf_counter() - t_pose0, total_frames)
    for qrec in quality_records:
        qrec.crop_bgr = None
        qrec.mask_crop = None

    return quality_records, quality_summary, per_frame_poses, pose_summary, effective_fps, disp_w, disp_h, total_frames


def _raise_if_low_quality(quality_summary: Dict[str, Any], total_frames: int, language: str) -> None:
    if quality_summary["valid_frames"] < 5:
        detail = (
            f"RHDA quality gate rejected most frames ({quality_summary['valid_frames']}/{total_frames} valid). "
            "Record a clear 90° side view without obstructions."
            if language.lower().startswith("en")
            else (
                f"Gate de calidad RHDA rechazó la mayoría de cuadros ({quality_summary['valid_frames']}/"
                f"{total_frames} válidos). Asegúrate de grabar en vista lateral 90° sin obstrucciones."
            )
        )
        raise HTTPException(status_code=422, detail=detail)


def _build_cotracker_segments(
    per_frame_poses: List[Dict[str, Any]],
    max_seg_len: int = 50,
) -> List[Dict[str, Any]]:
    """
    Splits per_frame_poses into directional runs (left vs right facing) and
    sub-segments of at most max_seg_len frames, selecting the optimal seed_frame
    (highest limb separation + confidence) per sub-segment for CoTracker3.
    """
    n = len(per_frame_poses)
    if n < 4:
        return []

    directions: List[str] = []
    for p in per_frame_poses:
        kpts = p.get("keypoints_norm") or {}
        nos = kpts.get("nostrils")
        hip = kpts.get("hip") or kpts.get("withers")
        if nos and hip:
            directions.append("right" if nos[0] >= hip[0] else "left")
        else:
            directions.append(directions[-1] if directions else "right")

    runs: List[tuple[int, int]] = []
    r_start = 0
    for i in range(1, n):
        if directions[i] != directions[r_start]:
            runs.append((r_start, i))
            r_start = i
    runs.append((r_start, n))

    segments: List[Dict[str, Any]] = []
    for rs, re_ in runs:
        if re_ - rs < 4:
            continue
        for cs in range(rs, re_, max_seg_len):
            ce = min(re_, cs + max_seg_len)
            if ce - cs < 4:
                if segments and segments[-1]["end"] == cs:
                    segments[-1]["end"] = ce
                continue

            best_f = cs
            best_score = -1.0
            for f in range(cs, ce):
                p = per_frame_poses[f]
                kpts = p.get("keypoints_norm") or {}
                conf = p.get("confidence") or {}
                lh = kpts.get("lh_hoof")
                rh = kpts.get("rh_hoof")
                lf = kpts.get("lf_hoof")
                rf = kpts.get("rf_hoof")
                if not (lh and rh and lf and rf):
                    continue
                sep = abs(lh[0] - rh[0]) + 0.5 * abs(lf[0] - rf[0])
                c_mean = 0.25 * (
                    float(conf.get("lh_hoof", 0.5))
                    + float(conf.get("rh_hoof", 0.5))
                    + float(conf.get("lf_hoof", 0.5))
                    + float(conf.get("rf_hoof", 0.5))
                )
                score = sep * (0.5 + c_mean)
                if score > best_score:
                    best_score = score
                    best_f = f

            seed_all = per_frame_poses[best_f].get("keypoints_norm") or {}
            # Track only mid/distal limb landmarks for left-vs-right chain disambiguation
            limb_keys = (
                "lf_knee", "lf_hoof", "rf_knee", "rf_hoof",
                "lh_hock", "lh_hoof", "rh_hock", "rh_hoof",
            )
            seed_kpts = {k: seed_all[k] for k in limb_keys if k in seed_all}
            if seed_kpts:
                segments.append({
                    "start": cs,
                    "end": ce,
                    "seed_frame": best_f,
                    "keypoints_norm": seed_kpts,
                })
    return segments


def _solve_chain_swap_viterbi(
    per_frame_poses: List[Dict[str, Any]],
    tracks_norm: Dict[str, Any],
    vis_map: Dict[str, Any],
    left_track_keys: tuple[str, ...],
    right_track_keys: tuple[str, ...],
    switch_penalty: float = 0.04,
) -> List[bool]:
    """
    2-state Viterbi over (keep=0, swap=1) comparing RTMPose's anatomical limb
    chains against CoTracker3's trajectories. Never alters joint geometry;
    only decides when an entire L/R limb chain should be swapped.
    """
    n = len(per_frame_poses)
    keep_costs = np.zeros(n, dtype=np.float64)
    swap_costs = np.zeros(n, dtype=np.float64)

    for f in range(n):
        k_norm = per_frame_poses[f].get("keypoints_norm") or {}
        c_keep = 0.0
        c_swap = 0.0
        w_sum = 0.0
        for lk, rk in zip(left_track_keys, right_track_keys):
            p_l = k_norm.get(lk)
            p_r = k_norm.get(rk)
            t_l_seq = tracks_norm.get(lk)
            t_r_seq = tracks_norm.get(rk)
            if not (p_l and p_r and isinstance(t_l_seq, list) and isinstance(t_r_seq, list)):
                continue
            if f >= len(t_l_seq) or f >= len(t_r_seq):
                continue
            ct_l = t_l_seq[f]
            ct_r = t_r_seq[f]
            if ct_l is None or ct_r is None:
                continue

            vl = float(vis_map[lk][f]) if lk in vis_map and f < len(vis_map[lk]) else 0.5
            vr = float(vis_map[rk][f]) if rk in vis_map and f < len(vis_map[rk]) else 0.5
            w = 0.5 * (max(0.2, vl) + max(0.2, vr))
            d_ll = ((p_l[0] - ct_l[0]) ** 2 + (p_l[1] - ct_l[1]) ** 2) ** 0.5
            d_rr = ((p_r[0] - ct_r[0]) ** 2 + (p_r[1] - ct_r[1]) ** 2) ** 0.5
            d_lr = ((p_l[0] - ct_r[0]) ** 2 + (p_l[1] - ct_r[1]) ** 2) ** 0.5
            d_rl = ((p_r[0] - ct_l[0]) ** 2 + (p_r[1] - ct_l[1]) ** 2) ** 0.5
            c_keep += w * (d_ll + d_rr)
            c_swap += w * (d_lr + d_rl)
            w_sum += w

        if w_sum > 0.0:
            keep_costs[f] = c_keep / w_sum
            swap_costs[f] = c_swap / w_sum

    dp = np.zeros((n, 2), dtype=np.float64)
    back = np.zeros((n, 2), dtype=np.int32)
    dp[0, 0] = keep_costs[0]
    dp[0, 1] = swap_costs[0] + switch_penalty
    for f in range(1, n):
        for s in (0, 1):
            emit = keep_costs[f] if s == 0 else swap_costs[f]
            c0 = dp[f - 1, 0] + (switch_penalty if s != 0 else 0.0)
            c1 = dp[f - 1, 1] + (switch_penalty if s != 1 else 0.0)
            if c0 <= c1:
                dp[f, s] = c0 + emit
                back[f, s] = 0
            else:
                dp[f, s] = c1 + emit
                back[f, s] = 1

    states = [False] * n
    cur = 0 if dp[n - 1, 0] <= dp[n - 1, 1] else 1
    states[n - 1] = bool(cur)
    for f in range(n - 1, 0, -1):
        cur = int(back[f, cur])
        states[f - 1] = bool(cur)
    return states


def _refine_poses_with_modal_cotracker(
    video_path: Path,
    per_frame_poses: List[Dict[str, Any]],
    width: int,
    height: int,
) -> bool:
    """
    Calls the Modal GPU CoTracker3 worker as an L/R limb-chain identity oracle.
    Preserves RTMPose AP-10K's exact anatomical joint coordinates (never
    introducing background drift or crossed limb lines) and only swaps entire
    contralateral chains (LF<->RF or LH<->RH) when CoTracker3 confirms a swap.
    Returns False on error or when MODAL_TRACKER_URL is unset (Phase 1.5 fallback).
    """
    modal_url = os.getenv("MODAL_TRACKER_URL", "").strip()
    if not modal_url or len(per_frame_poses) < 8 or not video_path.exists():
        return False

    segments = _build_cotracker_segments(per_frame_poses, max_seg_len=50)
    if not segments:
        return False

    timeout_s = float(os.getenv("MODAL_TRACKER_TIMEOUT_S", "45.0"))
    try:
        video_b64 = base64.b64encode(video_path.read_bytes()).decode("ascii")
        resp = httpx.post(
            modal_url,
            json={
                "video_b64": video_b64,
                "segments": segments,
                "max_frames": len(per_frame_poses),
                "max_dim": 448,
            },
            timeout=timeout_s,
        )
        if resp.status_code != 200:
            logger.warning("Modal CoTracker3 returned HTTP %s; falling back to Phase 1.5 CPU.", resp.status_code)
            return False

        data = resp.json()
        tracks_norm = data.get("tracks_norm") or {}
        vis_map = data.get("visibility") or {}
        if not tracks_norm:
            return False

        swap_fore = _solve_chain_swap_viterbi(
            per_frame_poses,
            tracks_norm,
            vis_map,
            ("lf_knee", "lf_hoof"),
            ("rf_knee", "rf_hoof"),
        )
        swap_hind = _solve_chain_swap_viterbi(
            per_frame_poses,
            tracks_norm,
            vis_map,
            ("lh_hock", "lh_hoof"),
            ("rh_hock", "rh_hoof"),
        )

        fore_pairs = (
            ("lf_shoulder", "rf_shoulder"),
            ("lf_knee", "rf_knee"),
            ("lf_fetlock", "rf_fetlock"),
            ("lf_hoof", "rf_hoof"),
        )
        hind_pairs = (
            ("lh_stifle", "rh_stifle"),
            ("lh_hock", "rh_hock"),
            ("lh_fetlock", "rh_fetlock"),
            ("lh_hoof", "rh_hoof"),
        )

        swapped_frames = 0
        for f_idx, pose in enumerate(per_frame_poses):
            k_norm = pose.get("keypoints_norm")
            k_px = pose.get("keypoints_px")
            conf = pose.get("confidence")
            if not isinstance(k_norm, dict) or not isinstance(k_px, dict):
                continue

            did_swap = False
            for do_swap, pairs in ((swap_fore[f_idx], fore_pairs), (swap_hind[f_idx], hind_pairs)):
                if not do_swap:
                    continue
                did_swap = True
                for lk, rk in pairs:
                    if lk in k_norm and rk in k_norm:
                        k_norm[lk], k_norm[rk] = k_norm[rk], k_norm[lk]
                    if lk in k_px and rk in k_px:
                        k_px[lk], k_px[rk] = k_px[rk], k_px[lk]
                    if isinstance(conf, dict) and lk in conf and rk in conf:
                        conf[lk], conf[rk] = conf[rk], conf[lk]
            if did_swap:
                swapped_frames += 1

        logger.info(
            "Modal CoTracker3 identity oracle checked %d segments (corrected %d frames).",
            len(segments),
            swapped_frames,
        )
        return True
    except Exception as exc:
        logger.warning("Modal CoTracker3 failed (%s); falling back to Phase 1.5 CPU.", exc)
        return False


def run_full_pipeline(
    video_path: Path,
    video_url: str,
    video_name: str,
    language: str = "es",
) -> Dict[str, Any]:
    """Executes all 4 HorseVision biomechanical modules in sequence on a real video file."""
    t_start = time.perf_counter()

    (
        quality_records,
        quality_summary,
        per_frame_poses,
        pose_summary,
        fps,
        width,
        height,
        total_frames,
    ) = _extract_quality_and_poses(video_path, language=language)
    duration_s = round(total_frames / max(fps, 1e-6), 3)

    if (
        pose_summary.get("source") != "synthetic_markers"
        and os.getenv("ENABLE_MODAL_COTRACKER", "").strip().lower() in ("1", "true", "yes")
    ):
        _refine_poses_with_modal_cotracker(video_path, per_frame_poses, width, height)

    # 3. DLC_Horse Kinematics & Stance/Swing Gait Segmentation
    kinematics = kinematics_engine.analyze(
        per_frame_poses=per_frame_poses,
        fps=fps,
        facing_direction=pose_summary["facing_direction"],
    )

    # 4. ElectrifAi Equine Symmetry & Lameness Detection
    symmetry = symmetry_engine.analyze(
        per_frame_poses=per_frame_poses,
        kinematics=kinematics,
        quality_summary=quality_summary,
        fps=fps,
    )

    sym_report = symmetry["symmetry_report"]
    ant_si = sym_report["anterior_si_pct"]
    post_si = sym_report["posterior_si_pct"]

    # Assemble strict per-frame JSON for HTML5 Canvas synchronization
    frames_payload: List[Dict[str, Any]] = []
    for idx in range(total_frames):
        qrec = quality_records[idx]
        prec = per_frame_poses[idx]
        krec = kinematics["per_frame"][idx]
        frames_payload.append(
            {
                "frame_index": idx,
                "timestamp_s": round(idx / max(fps, 1e-6), 4),
                "passed_gate": qrec.passed,
                "rejection_reason": qrec.rejection_reason,
                "confidence": qrec.confidence,
                "aspect_ratio": qrec.aspect_ratio,
                "bbox_norm": list(qrec.bbox_norm) if qrec.bbox_norm else None,
                "keypoints": prec["keypoints_norm"],
                "angles": krec["angles"],
                "stance_state": krec["stance_state"],
                "live_metrics": {
                    "hock_angle_deg": krec["active_hock_deg"],
                    "knee_angle_deg": krec["active_knee_deg"],
                    "croup_elevation_mm": krec["croup_elevation_mm"],
                    "back_flexion_deg": krec["back_flexion_deg"],
                    "anterior_symmetry_pct": ant_si,
                    "posterior_symmetry_pct": post_si,
                },
            }
        )

    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
    logger.info("Pipeline complete for %s: %d frames in %.2fs", video_name, total_frames, elapsed_ms / 1000.0)

    payload = {
        "session_id": uuid.uuid4().hex[:12],
        "video_url": video_url,
        "video_name": video_name,
        "fps": round(fps, 3),
        "resolution": {"width": width, "height": height},
        "duration_s": duration_s,
        "total_frames": total_frames,
        "processing_ms": elapsed_ms,
        "quality_gate": quality_summary,
        "pose_engine": pose_summary,
        "skeleton_edges": [list(edge) for edge in DLC_SKELETON_EDGES],
        "frames": frames_payload,
        "limbs": symmetry["limbs"],
        "kinematics_summary": {
            "stride_length_normalized": kinematics["stride_length_normalized"],
            "stride_length_m": kinematics["stride_length_m"],
            "withers_height_px": kinematics["withers_height_px"],
            "cadence_spm": kinematics["cadence_spm"],
            "back_rom_deg": kinematics["back_rom_deg"],
            "rom_deg": kinematics["back_rom_deg"],
            "back_flexion_min_deg": kinematics["back_flexion_min_deg"],
            "back_flexion_max_deg": kinematics["back_flexion_max_deg"],
            "savgol_window": pose_summary["savgol_window"],
            "savgol_polyorder": pose_summary["savgol_polyorder"],
            "jitter_reduction_pct": pose_summary["jitter_reduction_pct"],
        },
        "time_series": symmetry["time_series"],
        "symmetry_report": sym_report,
    }
    return _localize_analysis_payload(_sanitize_json(payload), language)


@app.get("/api/health")
def health_check() -> Dict[str, Any]:
    """Verifies readiness of YOLOv8 Quality Gate, Pose Extractor, Kinematics, and Symmetry engines."""
    return {
        "status": "ready",
        "banner": "YOLOv8 + Pose Engine Ready",
        "engines": {
            "quality_gate": quality_gate.engine_name,
            "pose_extractor": pose_extractor.engine_name,
            "kinematics": "DLC_Horse Trigonometry + 1st-Derivative Hoof Segmentation",
            "symmetry": "ElectrifAi Head Nod & Pelvic Hike Engine",
        },
        "demo_presets": list(DEMO_VIDEOS.keys()),
    }


@app.get("/api/videos/{filename}")
def serve_video(filename: str) -> FileResponse:
    """Serves uploaded or demo MP4 videos with byte-range streaming support."""
    safe_name = Path(filename).name
    for folder in (UPLOADS_DIR, ASSETS_DIR):
        candidate = folder / safe_name
        if candidate.exists() and candidate.is_file():
            media_type = "video/quicktime" if candidate.suffix.lower() == ".mov" else "video/mp4"
            return FileResponse(path=str(candidate), media_type=media_type, filename=safe_name)
    raise HTTPException(status_code=404, detail="Video no encontrado.")


@app.delete("/api/account/uploads")
async def delete_account_video_uploads(authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    """Deletes only uploaded videos referenced by the authenticated user's saved evaluations."""
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise HTTPException(status_code=503, detail="Supabase account verification is not configured.")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required.")

    headers = {
        "apikey": SUPABASE_ANON_KEY,
        "Authorization": authorization,
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            user_response = await client.get(f"{SUPABASE_URL}/auth/v1/user", headers=headers)
            if user_response.status_code != 200:
                raise HTTPException(status_code=401, detail="Invalid or expired session.")
            user_id = user_response.json().get("id")
            if not user_id:
                raise HTTPException(status_code=401, detail="Unable to identify the signed-in user.")

            evaluation_rows: List[Dict[str, Any]] = []
            offset = 0
            page_size = 500
            while True:
                response = await client.get(
                    f"{SUPABASE_URL}/rest/v1/horsevision_evaluations",
                    headers={**headers, "Range": f"{offset}-{offset + page_size - 1}"},
                    params={"select": "payload", "user_id": f"eq.{user_id}"},
                )
                if response.status_code != 200:
                    logger.error("Could not list owned evaluations for account deletion: %s", response.status_code)
                    raise HTTPException(status_code=502, detail="Could not verify the account's video records.")
                page = response.json()
                evaluation_rows.extend(page)
                if len(page) < page_size:
                    break
                offset += page_size
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Account video cleanup verification failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not verify the account's video records.") from exc

    owned_video_prefixes = set()
    for row in evaluation_rows:
        payload = row.get("payload") or {}
        analysis = payload.get("analysis_data") or {}
        for url in (payload.get("video_url"), analysis.get("video_url")):
            if not isinstance(url, str):
                continue
            name = Path(urlparse(url).path).name
            match = re.fullmatch(r"(horse_[0-9a-f]{10})(?:_h264)?\.(?:mp4|mov|m4v|avi)", name, re.I)
            if match:
                owned_video_prefixes.add(match.group(1))

    deleted = 0
    if owned_video_prefixes:
        for candidate in UPLOADS_DIR.iterdir():
            if not candidate.is_file():
                continue
            match = re.match(r"^(horse_[0-9a-f]{10})(?:_h264)?\.(?:mp4|mov|m4v|avi)$", candidate.name, re.I)
            if match and match.group(1) in owned_video_prefixes:
                candidate.unlink(missing_ok=True)
                deleted += 1

    return {"deleted_videos": deleted}


@app.post("/api/analyze")
async def analyze_video(
    video: Optional[UploadFile] = File(None),
    demo_preset: Optional[str] = Form(None),
    language: str = Form("es"),
) -> Dict[str, Any]:
    """
    Receives an uploaded .mp4/.mov video (or selects a real demo video file when
    demo_preset is provided), executes all 4 biomechanical pipeline modules in
    sequence, and returns the strict analysis JSON.
    """
    english = language.lower().startswith("en")
    if video is not None:
        ext = Path(video.filename or "upload.mp4").suffix.lower()
        if ext not in (".mp4", ".mov", ".m4v", ".avi"):
            raise HTTPException(
                status_code=400,
                detail="Unsupported format. Use .mp4 or .mov." if english else "Formato no soportado. Usa .mp4 o .mov.",
            )

        uid = uuid.uuid4().hex[:10]
        raw_path = UPLOADS_DIR / f"horse_{uid}{ext}"
        content = await video.read()
        if not content:
            raise HTTPException(
                status_code=400,
                detail="The video file is empty." if english else "El archivo de video está vacío.",
            )
        raw_path.write_bytes(content)

        playable_path = _ensure_browser_mp4(raw_path, UPLOADS_DIR / f"horse_{uid}_h264.mp4")
        video_url = f"/api/videos/{playable_path.name}"
        return run_full_pipeline(
            playable_path,
            video_url=video_url,
            video_name=video.filename or playable_path.name,
            language=language,
        )

    if demo_preset:
        preset_key = demo_preset.strip().lower()
        if preset_key not in DEMO_VIDEOS:
            detail = f"Invalid demo preset: {demo_preset}" if english else f"Demo preset inválido: {demo_preset}"
            raise HTTPException(status_code=400, detail=detail)
        demo_path = DEMO_VIDEOS[preset_key]
        video_url = f"/api/videos/{demo_path.name}"
        return run_full_pipeline(demo_path, video_url=video_url, video_name=demo_path.name, language=language)

    detail = (
        "Upload a video or select a valid demo."
        if english
        else "Debes enviar un archivo de video o un preset demo válido."
    )
    raise HTTPException(status_code=400, detail=detail)


DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"


class AIReportRequest(BaseModel):
    horse_name: Optional[str] = "Equino"
    discipline: Optional[str] = "Deporte Ecuestre"
    age: Optional[str] = "No especificada"
    notes: Optional[str] = ""
    language: Optional[str] = "es"
    symmetry_report: Optional[Dict[str, Any]] = None
    kinematics_summary: Optional[Dict[str, Any]] = None
    limbs: Optional[Dict[str, Any]] = None
    analysis_data: Optional[Dict[str, Any]] = None


@app.post("/api/ai-report")
async def generate_ai_report(request: AIReportRequest) -> Dict[str, Any]:
    """
    Connects to DeepSeek API to synthesize raw kinematic and symmetry metrics
    into an elite sports veterinary clinical diagnosis and tailored 4-week
    biomechanical rehabilitation & training plan.
    """
    ad = request.analysis_data or {}
    sym = request.symmetry_report or ad.get("symmetry_report") or {}
    kin = request.kinematics_summary or ad.get("kinematics_summary") or {}
    limbs = request.limbs or ad.get("limbs") or ad.get("limb_kinematics") or {}

    # Format limbs summary for prompt
    limbs_str = ""
    for code in ("LF", "RF", "LH", "RH"):
        l_data = limbs.get(code, {})
        limbs_str += (
            f"  - {code} ({l_data.get('label_es', code)}): SI={l_data.get('si_pct', 0)}%, "
            f"Apoyo={round(l_data.get('stance_ms', 0))}ms, Vuelo={round(l_data.get('swing_ms', 0))}ms, "
            f"Duty Factor={l_data.get('stance_pct', 50)}%, "
            f"Protracción=+{l_data.get('protraction_deg', 0)}°, Retracción=-{l_data.get('retraction_deg', 0)}°, "
            f"Elevación Casco={l_data.get('max_clearance_mm', 0)}mm, ROM={l_data.get('rom_deg', 0)}°.\n"
        )

    response_language = "English" if (request.language or "es").lower().startswith("en") else "Spanish"
    system_prompt = (
        "Eres un Médico Veterinario de Élite Especialista en Biomecánica y Medicina Deportiva Equina "
        "(Diplomate ACVSMR / ECVSMR con experiencia en sistemas objetivos Sleip y Lameness Locator). "
        "Analizas datos cinemáticos objetivos y elaboras un informe clínico de rigor científico "
        "junto con un programa de fisioterapia, trabajo correctivo y ejercicios específicos para el caballo.\n"
        "Debes responder EXCLUSIVAMENTE con un JSON válido y bien estructurado con el siguiente formato exacto:\n"
        "{\n"
        '  "executive_summary": "Párrafo de resumen clínico global...",\n'
        '  "clinical_grade": "Diagnóstico conciso del grado de asimetría o cojera (ej: Claudicación Subclínica Posterior Izquierda Grado 2/5 AAEP)",\n'
        '  "risk_level": "Bajo | Moderado | Alto",\n'
        '  "biomechanical_breakdown": {\n'
        '     "head_and_neck": "Análisis del cabeceo, impacto anterior ΔYmin y empuje anterior ΔYmax...",\n'
        '     "pelvis_and_propulsion": "Análisis del movimiento de grupa, impacto posterior ΔYmin y empuje posterior ΔYmax...",\n'
        '     "thoracolumbar_back": "Análisis del ROM toracolumbar del dorso y su impacto en la transmisión de energía...",\n'
        '     "limb_dynamics": "Análisis de protracción/retracción, elevación de casco y fases de apoyo/vuelo..."\n'
        "  },\n"
        '  "rehabilitation_plan": {\n'
        '     "target_goal": "Objetivo biomecánico del programa...",\n'
        '     "weekly_phases": [\n'
        '        {"phase": "Semanas 1-2 (Fase Aguda / Movilidad)", "focus": "Objetivo principal...", "routine": "Descripción de la carga y rutina..."},\n'
        '        {"phase": "Semanas 3-4 (Fase de Fortalecimiento y Simetría)", "focus": "Objetivo...", "routine": "Descripción..."}\n'
        "     ],\n"
        '     "corrective_exercises": [\n'
        '        {"name": "Nombre del ejercicio", "category": "Cavalletti | Cuerda | Core / Propiocepción | Monta", "frequency": "3 veces por semana", "duration": "15 min", "instructions": "Instrucciones paso a paso...", "biomechanical_benefit": "Por qué corrige la deficiencia detectada..."}\n'
        "     ]\n"
        "  },\n"
        '  "farriery_and_vet_notes": "Indicaciones para el herrador (balance podal) y veterinario de campo...",\n'
        '  "followup_recommendation": "Plazo sugerido para el próximo re-escaneo con la app (ej: 21 días) y signos de alerta."\n'
        "}"
        f"\n\nCRITICAL LANGUAGE REQUIREMENT: Write every report value, explanation, recommendation, and exercise instruction in {response_language}. Keep the JSON keys exactly as specified."
    )

    user_content = (
        f"DATOS DEL EQUINO EVALUADO:\n"
        f"- Nombre: {request.horse_name}\n"
        f"- Disciplina: {request.discipline}\n"
        f"- Edad / Notas adicionales: {request.age} | {request.notes or 'Ninguna'}\n\n"
        f"MÉTRICAS CINEMÁTICAS OBJETIVAS:\n"
        f"- Score Global de Simetría: {sym.get('global_score', 0)}/100 (Clasificación: {sym.get('grade_label', 'N/A')})\n"
        f"- Decisión Clínica Algorítmica: {sym.get('clinical_decision', 'N/A')}\n"
        f"- Impacto Anterior (ΔYmin): {sym.get('fore_impact_asym_mm', 0)} mm\n"
        f"- Impulso Anterior (ΔYmax): {sym.get('fore_pushoff_asym_mm', 0)} mm\n"
        f"- Impacto Posterior (ΔYmin): {sym.get('hind_impact_asym_mm', 0)} mm\n"
        f"- Impulso Posterior (ΔYmax): {sym.get('hind_pushoff_asym_mm', 0)} mm\n"
        f"- Rango de Movimiento (ROM) Toracolumbar / Dorso: {kin.get('back_rom_deg', 0)}° (Valores de referencia saludables en trote: 7.0° a 11.0°)\n"
        f"- Longitud de Zancada: {kin.get('stride_length_m', 0)} m (Normalizada: {kin.get('stride_length_normalized', 0)})\n"
        f"- Cadencia: {kin.get('cadence_spm', 0)} pasos/min\n\n"
        f"DESGLOSE POR EXTREMIDAD:\n"
        f"{limbs_str}\n"
        + (
            "Please write the detailed report in English and include an actionable rehabilitation plan."
            if response_language == "English"
            else "Por favor, elabora el reporte médico detallado en español con un plan de rehabilitación ejecutable."
        )
    )

    try:
        api_key = os.getenv("DEEPSEEK_API_KEY", DEEPSEEK_API_KEY).strip()
        if not api_key:
            raise HTTPException(status_code=503, detail="DEEPSEEK_API_KEY no configurada en el servidor.")
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(
                DEEPSEEK_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "deepseek-chat",
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.25,
                },
            )

        if resp.status_code != 200:
            logger.error(f"DeepSeek API error ({resp.status_code}): {resp.text}")
            raise HTTPException(
                status_code=resp.status_code,
                detail=f"Error en servicio de IA DeepSeek: {resp.text}",
            )

        data = resp.json()
        raw_text = data["choices"][0]["message"]["content"]
        parsed_report = json.loads(raw_text)

        # Enforce metadata
        parsed_report["metadata"] = {
            "horse_name": request.horse_name,
            "discipline": request.discipline,
            "evaluation_timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ai_engine": "DeepSeek Biomechanics Clinical Specialist (V3)",
            "global_score": sym.get("global_score", 0),
        }

        return _sanitize_json(parsed_report)

    except json.JSONDecodeError as jde:
        logger.error(f"Failed to parse DeepSeek JSON response: {jde}")
        raise HTTPException(status_code=500, detail="La IA no devolvió un formato JSON válido.")
    except Exception as e:
        logger.error(f"Unexpected error in /api/ai-report: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class ChatMessage(BaseModel):
    role: str
    content: str


class AIChatRequest(BaseModel):
    horse_name: Optional[str] = "Equino"
    discipline: Optional[str] = "Deporte Ecuestre"
    language: Optional[str] = None
    symmetry_report: Optional[Dict[str, Any]] = None
    kinematics_summary: Optional[Dict[str, Any]] = None
    messages: List[ChatMessage]


@app.post("/api/ai-chat")
async def chat_with_vet_ai(request: AIChatRequest) -> Dict[str, Any]:
    """
    RealHorse 'Vet Chat' killer feature: Instant conversational consultation
    with an AI Equine Sports Medicine Veterinarian, working either with live
    kinematic metrics or as a standalone specialist advisor.
    """
    sym = request.symmetry_report or {}
    kin = request.kinematics_summary or {}
    fallback_language = "English" if (request.language or "es").lower().startswith("en") else "Spanish"

    if sym.get("global_score") is not None:
        back_rom = kin.get("back_rom_deg") or 8.2
        stride_len = kin.get("stride_length_m") or 2.38
        cadence = kin.get("cadence_spm") or 84
        context_block = (
            f"EXPEDIENTE CINEMÁTICO REAL DEL CABALLO (medido por visión artificial 2D con cámara, sin sensores físicos):\n"
            f"- Score Global: {sym.get('global_score', 0)}/100 ({sym.get('grade_label', 'N/A')})\n"
            f"- Diagnóstico: {sym.get('clinical_decision', 'N/A')}\n"
            f"- Impacto Anterior: {sym.get('fore_impact_asym_mm', 0)} mm | Impulso Anterior: {sym.get('fore_pushoff_asym_mm', 0)} mm\n"
            f"- Impacto Posterior: {sym.get('hind_impact_asym_mm', 0)} mm | Impulso Posterior: {sym.get('hind_pushoff_asym_mm', 0)} mm\n"
            f"- ROM Toracolumbar (Dorso): {back_rom}° (Normal: 7°-11°)\n"
            f"- Zancada: {stride_len} m | Cadencia: {cadence} pasos/min\n\n"
        )
        guidelines_block = (
            "1. Sé empático, claro, profesional y directo (máximo 2 a 3 párrafos cortos).\n"
            f"2. Basa tus recomendaciones específicamente en sus métricas (ej: dorso de {back_rom}° o la asimetría medida). Ten presente que HorseVision analiza video 2D con la cámara del teléfono, nunca menciones sensores físicos ni acelerómetros.\n"
            "3. Da pautas prácticas sobre manejo, ejercicios, herraje y cuándo llamar a su veterinario de cabecera si hay dolor agudo.\n"
            "4. Reply in the same language as the user's latest message. That message's language is authoritative. Use clean text without ### headings or excessive markdown."
        )
    else:
        context_block = (
            "MODO DE CONSULTA GENERAL PREVENTIVA (sin video reciente adjunto; HorseVision evalúa trote mediante visión artificial 2D con cámara, sin sensores físicos):\n"
            "El propietario o entrenador desea asesoría experta sobre entrenamiento, biomecánica, prevención de lesiones, herraje o manejo diario.\n\n"
        )
        guidelines_block = (
            "1. Sé empático, claro, práctico y profesional (máximo 2 a 3 párrafos cortos).\n"
            "2. Responde consultas sobre entrenamiento, cuidado, calentamiento, herraje, biomecánica preventiva y bienestar equino.\n"
            "3. Recomienda cuándo es conveniente grabar un trote de 20 segundos en línea recta o círculo a la cuerda con la cámara de HorseVision o consultar a su veterinario presencial ante señales de dolor.\n"
            "4. Reply in the same language as the user's latest message. That message's language is authoritative. Use clean text without ### headings or excessive markdown."
        )

    system_prompt = (
        f"Eres el Dr. Especialista Veterinario Senior de HorseVision (Diplomate ACVSMR en Biomecánica Equina). "
        f"Estás en una sesión de consulta interactiva (Vet Chat) con el dueño o entrenador del caballo '{request.horse_name}' "
        f"(Disciplina: {request.discipline}).\n"
        f"{context_block}"
        f"PAUTAS DE RESPUESTA:\n"
        f"{guidelines_block}\n"
        f"MANDATORY LANGUAGE RULE: Respond entirely in the same language used by the user's most recent message. The question's language overrides the app language and all earlier context. If the latest message is too short to identify, use {fallback_language}. Do not switch languages."
    )

    deepseek_messages = [{"role": "system", "content": system_prompt}]
    for msg in request.messages:
        deepseek_messages.append({"role": msg.role, "content": msg.content})

    try:
        api_key = os.getenv("DEEPSEEK_API_KEY", DEEPSEEK_API_KEY).strip()
        if not api_key:
            raise HTTPException(status_code=503, detail="DEEPSEEK_API_KEY no configurada en el servidor.")
        async with httpx.AsyncClient(timeout=35.0) as client:
            resp = await client.post(
                DEEPSEEK_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "deepseek-chat",
                    "messages": deepseek_messages,
                    "temperature": 0.4,
                },
            )

        if resp.status_code != 200:
            raise HTTPException(status_code=resp.status_code, detail=resp.text)

        data = resp.json()
        reply_content = data["choices"][0]["message"]["content"]
        return {"role": "assistant", "content": reply_content}

    except Exception as e:
        logger.error(f"Error in /api/ai-chat: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# PayPal Paywall & Subscriptions Integration
# ---------------------------------------------------------------------------
PAYPAL_CLIENT_ID = os.getenv(
    "PAYPAL_CLIENT_ID",
    "BAANE3LHKnrMKf-jZ-ez5-Xkoi3dhx19UkuhHfyj6c5uWRy1lb3B5FiOt1NBUej1AatHi1xHGVjeQAZ2ag",
)
PAYPAL_SECRET_KEY = os.getenv("PAYPAL_SECRET_KEY", "").strip()
PAYPAL_API_BASE = os.getenv("PAYPAL_API_BASE", "https://api-m.paypal.com")
PAYPAL_ENV = os.getenv("PAYPAL_ENV", "live")

PLAN_CONFIG = {
    "1-horse": {
        "name": "HorseVision · Plan 1 Caballo",
        "monthly_price": 6.99,
        "yearly_price": 67.00,
        "trial_days": 7,
        "description": "7 días de prueba gratis. Luego cobro de $6.99/mes.",
    },
    "3-horses": {
        "name": "HorseVision · Plan Hasta 5 Caballos",
        "monthly_price": 15.99,
        "yearly_price": 149.00,
        "trial_days": 0,
        "description": "Acceso hasta 5 caballos. Cobro inmediato de $15.99/mes.",
    },
    "50-horses": {
        "name": "HorseVision · Plan Hasta 50 Caballos",
        "monthly_price": 99.00,
        "yearly_price": 890.00,
        "trial_days": 0,
        "description": "Haras & Clínicas hasta 50 caballos. Cobro inmediato de $99.00/mes.",
    },
}

class PayPalCreateOrderRequest(BaseModel):
    plan_id: str = "1-horse"
    billing_cycle: str = "monthly"  # "monthly" | "yearly"

class PayPalCaptureOrderRequest(BaseModel):
    order_id: str
    plan_id: str = "1-horse"

async def get_paypal_token() -> str:
    if not PAYPAL_CLIENT_ID.strip() or not PAYPAL_SECRET_KEY:
        raise HTTPException(
            status_code=503,
            detail="Credenciales de PayPal no configuradas en el servidor.",
        )

    async with httpx.AsyncClient(timeout=15.0) as client:
        res = await client.post(
            f"{PAYPAL_API_BASE}/v1/oauth2/token",
            data={"grant_type": "client_credentials"},
            auth=(PAYPAL_CLIENT_ID, PAYPAL_SECRET_KEY),
        )
        if res.status_code != 200:
            logger.error(f"Error fetching PayPal token: {res.text}")
            raise HTTPException(status_code=502, detail="Error de autenticación con PayPal")
        return res.json()["access_token"]

@app.get("/api/paypal/config")
async def get_paypal_config():
    return {
        "client_id": PAYPAL_CLIENT_ID,
        "env": PAYPAL_ENV,
        "plans": PLAN_CONFIG,
    }

@app.post("/api/paypal/create-order")
async def create_paypal_order(req: PayPalCreateOrderRequest):
    plan = PLAN_CONFIG.get(req.plan_id, PLAN_CONFIG["1-horse"])
    price = plan["monthly_price"] if req.billing_cycle == "monthly" else plan["yearly_price"]

    token = await get_paypal_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    order_payload = {
        "intent": "CAPTURE",
        "purchase_units": [
            {
                "reference_id": f"sub_{req.plan_id}_{int(time.time())}",
                "description": f"{plan['name']} - {'7 Días de Prueba Gratis, luego ' if plan['trial_days'] > 0 else ''}${price:.2f} USD",
                "custom_id": json.dumps({
                    "plan_id": req.plan_id,
                    "trial_days": plan["trial_days"],
                    "billing_cycle": req.billing_cycle,
                }),
                "amount": {
                    "currency_code": "USD",
                    "value": f"{price:.2f}",
                },
            }
        ],
        "application_context": {
            "brand_name": "HorseVision Equine Biomechanics",
            "locale": "es-ES",
            "landing_page": "BILLING",
            "user_action": "PAY_NOW",
        },
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        res = await client.post(
            f"{PAYPAL_API_BASE}/v2/checkout/orders",
            headers=headers,
            json=order_payload,
        )
        if res.status_code not in (200, 201):
            logger.error(f"Error creating PayPal order: {res.text}")
            raise HTTPException(status_code=res.status_code, detail=f"PayPal error: {res.text}")
        order_data = res.json()
        return {
            "order_id": order_data["id"],
            "plan_id": req.plan_id,
            "trial_days": plan["trial_days"],
            "amount": price,
            "status": order_data.get("status"),
        }

@app.post("/api/paypal/capture-order")
async def capture_paypal_order(req: PayPalCaptureOrderRequest):
    plan = PLAN_CONFIG.get(req.plan_id, PLAN_CONFIG["1-horse"])
    token = await get_paypal_token()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        res = await client.post(
            f"{PAYPAL_API_BASE}/v2/checkout/orders/{req.order_id}/capture",
            headers=headers,
        )
        if res.status_code not in (200, 201):
            logger.error(f"Error capturing PayPal order {req.order_id}: {res.text}")
            raise HTTPException(status_code=res.status_code, detail=f"Error al capturar orden PayPal: {res.text}")

        capture_data = res.json()
        return {
            "status": "COMPLETED",
            "order_id": req.order_id,
            "plan_id": req.plan_id,
            "trial_days": plan["trial_days"],
            "capture_id": capture_data.get("id"),
            "message": f"¡Suscripción a {plan['name']} activada exitosamente con PayPal!",
        }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
