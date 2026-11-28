"""
modal_tracker.py
Phase 2 GPU Serverless Worker (Modal + Meta CoTracker3 Offline).

Receives an MP4 video + directional segment seed keypoints from Railway,
runs bidirectional spatio-temporal point tracking (CoTracker3) on an NVIDIA
T4/L4 GPU, and returns locked pixel-accurate trajectories + visibility masks
that survive limb crossovers and occlusions.
"""

from __future__ import annotations

import base64
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import modal

APP_NAME = "horsevision-cotracker3"

cotracker_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg", "libgl1", "libglib2.0-0", "git")
    .pip_install(
        "torch==2.5.1",
        "torchvision==0.20.1",
        "opencv-python-headless>=4.9.0",
        "numpy>=1.26.0,<2.0",
        "fastapi[standard]>=0.115.0",
        "einops>=0.7.0",
        "timm>=0.9.12",
        "huggingface_hub>=0.23.0",
    )
    .run_commands(
        'python3 -c "import torch; torch.hub.load(\'facebookresearch/co-tracker\', \'cotracker3_offline\', trust_repo=True)"'
    )
)

app = modal.App(APP_NAME)


@app.cls(
    image=cotracker_image,
    gpu="T4",
    scaledown_window=120,
    timeout=180,
)
class EquineCoTrackerWorker:
    @modal.enter()
    def load_model(self) -> None:
        import torch

        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = torch.hub.load(
            "facebookresearch/co-tracker",
            "cotracker3_offline",
            trust_repo=True,
        ).to(self.device)
        self.model.eval()

    def _run_window(
        self,
        frames_np: "np.ndarray",
        w_start: int,
        w_end: int,
        seed_global: int,
        seed_xy_px: "np.ndarray",
    ):
        import numpy as np
        import torch

        local_seed = float(seed_global - w_start)
        queries_list = [
            [local_seed, float(xy[0]), float(xy[1])]
            for xy in seed_xy_px
        ]
        video_seg = (
            torch.from_numpy(frames_np[w_start:w_end])
            .permute(0, 3, 1, 2)[None]
            .float()
            .to(self.device)
        )
        queries_t = torch.tensor(queries_list, dtype=torch.float32, device=self.device).unsqueeze(0)

        with torch.amp.autocast("cuda", dtype=torch.float16, enabled=(self.device == "cuda")):
            pred_tracks, pred_vis = self.model(video_seg, queries=queries_t)
        tr_np = pred_tracks[0].detach().float().cpu().numpy()  # (T_win, N, 2)
        vi_np = pred_vis[0].detach().float().cpu().numpy()
        if vi_np.ndim == 3:
            vi_np = vi_np[..., 0]

        del video_seg, queries_t, pred_tracks, pred_vis
        if self.device == "cuda":
            torch.cuda.empty_cache()
        return tr_np, vi_np

    @modal.fastapi_endpoint(method="POST")
    def track_segments(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Expected JSON payload:
        {
          "video_b64": "<base64 MP4 bytes>",
          "max_frames": 300,
          "max_dim": 640,
          "segments": [
            {
              "start": 0,
              "end": 124,
              "seed_frame": 50,
              "keypoints_norm": { "lf_hoof": [x, y], ... }
            },
            ...
          ]
        }
        Returns:
        {
          "status": "ok",
          "num_frames": int,
          "tracks_norm": { keypoint_name: [[x, y], ...] },
          "visibility": { keypoint_name: [v, ...] }
        }
        """
        import cv2
        import numpy as np
        import torch

        video_b64 = payload.get("video_b64")
        segments: List[Dict[str, Any]] = payload.get("segments") or []
        max_frames = int(payload.get("max_frames") or 300)
        max_dim = int(payload.get("max_dim") or 448)

        if not video_b64 or not segments:
            return {"status": "error", "detail": "Missing video_b64 or segments"}

        video_bytes = base64.b64decode(video_b64)
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=True) as tmp:
            tmp.write(video_bytes)
            tmp.flush()

            cap = cv2.VideoCapture(tmp.name)
            if not cap.isOpened():
                return {"status": "error", "detail": "Could not open decoded video"}

            raw_fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
            if raw_fps <= 1.0 or raw_fps > 240.0:
                raw_fps = 30.0
            frame_step = max(1, int(round(raw_fps / 30.0)))

            frames_rgb: List[np.ndarray] = []
            frame_idx = 0
            while len(frames_rgb) < max_frames:
                ret, frame_bgr = cap.read()
                if not ret:
                    break
                if frame_idx % frame_step == 0:
                    fh, fw = frame_bgr.shape[:2]
                    if max(fh, fw) > max_dim:
                        scale = max_dim / float(max(fh, fw))
                        nw = max(2, int(round(fw * scale)) & ~1)
                        nh = max(2, int(round(fh * scale)) & ~1)
                        frame_bgr = cv2.resize(frame_bgr, (nw, nh), interpolation=cv2.INTER_AREA)
                    frames_rgb.append(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB))
                frame_idx += 1
            cap.release()

        n_frames = len(frames_rgb)
        if n_frames < 4:
            return {"status": "error", "detail": "Too few frames for CoTracker3"}

        h, w = frames_rgb[0].shape[:2]
        frames_np = np.stack(frames_rgb, axis=0)  # (T, H, W, 3)

        all_kpts = sorted({k for seg in segments for k in (seg.get("keypoints_norm") or {}).keys()})
        tracks_out = {k: [None] * n_frames for k in all_kpts}
        vis_out = {k: [0.0] * n_frames for k in all_kpts}

        def _store_range(kpt_names, tr_np, vi_np, w_start, fill_start, fill_end):
            for ki, k_name in enumerate(kpt_names):
                for g_t in range(fill_start, fill_end):
                    t_loc = g_t - w_start
                    nx = float(np.clip(tr_np[t_loc, ki, 0] / float(w), 0.0, 1.0))
                    ny = float(np.clip(tr_np[t_loc, ki, 1] / float(h), 0.0, 1.0))
                    tracks_out[k_name][g_t] = [round(nx, 5), round(ny, 5)]
                    vis_out[k_name][g_t] = round(float(vi_np[t_loc, ki]), 3)

        max_chunk = 50
        overlap = 5

        with torch.inference_mode():
            for seg in segments:
                s_idx = max(0, int(seg["start"]))
                e_idx = min(n_frames, int(seg["end"]))
                if e_idx - s_idx < 4:
                    continue

                seed_f = max(s_idx, min(e_idx - 1, int(seg["seed_frame"])))
                seg_kpts: Dict[str, List[float]] = seg.get("keypoints_norm") or {}
                kpt_names = list(seg_kpts.keys())
                if not kpt_names:
                    continue

                init_xy_px = np.array(
                    [[float(seg_kpts[k][0]) * w, float(seg_kpts[k][1]) * h] for k in kpt_names],
                    dtype=np.float32,
                )

                if e_idx - s_idx <= max_chunk:
                    tr_np, vi_np = self._run_window(frames_np, s_idx, e_idx, seed_f, init_xy_px)
                    _store_range(kpt_names, tr_np, vi_np, s_idx, s_idx, e_idx)
                    continue

                # Backward pass from seed_f down to s_idx
                if seed_f >= s_idx:
                    cur_end = seed_f + 1
                    cur_seed = seed_f
                    cur_xy = init_xy_px
                    while cur_end > s_idx:
                        w_start = max(s_idx, cur_end - max_chunk)
                        w_end = cur_end
                        if w_end - w_start < 4:
                            w_end = min(e_idx, w_start + 4)
                        tr_np, vi_np = self._run_window(frames_np, w_start, w_end, cur_seed, cur_xy)
                        _store_range(kpt_names, tr_np, vi_np, w_start, w_start, cur_end)
                        if w_start == s_idx:
                            break
                        next_seed = min(w_end - 1, w_start + overlap - 1)
                        cur_xy = tr_np[next_seed - w_start]
                        cur_seed = next_seed
                        cur_end = next_seed + 1

                # Forward pass from seed_f up to e_idx
                if seed_f < e_idx - 1:
                    cur_start = seed_f
                    cur_seed = seed_f
                    cur_xy = init_xy_px
                    while cur_start < e_idx:
                        w_start = cur_start
                        w_end = min(e_idx, w_start + max_chunk)
                        if w_end - w_start < 4:
                            w_start = max(s_idx, w_end - 4)
                        tr_np, vi_np = self._run_window(frames_np, w_start, w_end, cur_seed, cur_xy)
                        _store_range(kpt_names, tr_np, vi_np, w_start, cur_start, w_end)
                        if w_end == e_idx:
                            break
                        next_seed = max(w_start, w_end - overlap)
                        cur_xy = tr_np[next_seed - w_start]
                        cur_seed = next_seed
                        cur_start = next_seed

        return {
            "status": "ok",
            "num_frames": n_frames,
            "width": w,
            "height": h,
            "tracks_norm": tracks_out,
            "visibility": vis_out,
        }
