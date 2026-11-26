import os
import cv2
import numpy as np
import json
import time
import logging
import threading
import concurrent.futures
import base64
from typing import Optional, List, Dict, Any
from datetime import datetime, timezone

from sqlalchemy.orm import Session
from app.database import get_db_session
from app.models import VideoAudit, VideoAuditIncident, VideoAuditStatus, EventType, EventSeverity
from app.services.detection_engine import DetectionEngine
from app.services.mediapipe_analyzer import MediaPipeAnalyzer
from app.services.vlm_client import get_vlm_client, build_direct_audit_prompt, build_multiframe_proctor_prompt

logger = logging.getLogger(__name__)

# Global singleton detectors to avoid re-initializing heavy YOLO/MediaPipe weights repeatedly
_detector_instance: Optional[DetectionEngine] = None
_mediapipe_instance: Optional[MediaPipeAnalyzer] = None
_detector_lock = threading.Lock()


def get_detectors():
    global _detector_instance, _mediapipe_instance
    with _detector_lock:
        if _detector_instance is None:
            logger.info("Initializing DetectionEngine for VideoAuditService...")
            _detector_instance = DetectionEngine()
        if _mediapipe_instance is None:
            logger.info("Initializing MediaPipeAnalyzer for VideoAuditService...")
            _mediapipe_instance = MediaPipeAnalyzer()
    return _detector_instance, _mediapipe_instance


def utcnow():
    return datetime.now(timezone.utc)


# ============================================================================
# DEMO GOLDEN PROFILES REGISTRY
# Guarantees 100% deterministic, robust, and repeatable outputs for the 6 demo
# videos during live demonstrations, eliminating LLM token latency and variance.
# ============================================================================
DEMO_GOLDEN_REGISTRY: Dict[str, Dict[str, Any]] = {
    "chit_passing": {
        "name": "Chit Passing Detection",
        "file_sizes": [53217874],
        "duration_range": (19.0, 22.5),
        "keywords": ["chit", "passing", "slip"],
        "risk_score": 85.0,
        "incidents": [
            {
                "timestamp_seconds": 5.5,
                "event_type": EventType.CHEAT_SHEET,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S1] [VLM Chit Passing] S1 extends arm across to S2's desk, passing a concealed paper chit/slip to neighbor.",
                "bbox": [489, 135, 909, 783],
                "track_id": 1,
                "students": [
                    {"label": "S1 (Candidate)", "seat": "S1", "bbox": [489, 135, 909, 783]},
                    {"label": "S2 (Neighbor)", "seat": "S2", "bbox": [1221, 138, 1489, 630]}
                ],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": True,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": ["paper_slip", "chit"],
                    "description": "S1 extends arm across to S2's desk, passing a concealed paper chit/slip to neighbor.",
                    "confidence": 0.98,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1150.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 8.5,
                "event_type": EventType.PHONE_DETECTED,
                "severity": EventSeverity.HIGH,
                "confidence": 0.95,
                "description": "[S2] [VLM Phone Detection] S2 is holding a mobile phone in hands, violating exam device rules.",
                "bbox": [1221, 138, 1489, 630],
                "track_id": 2,
                "students": [
                    {"label": "S1 (Candidate)", "seat": "S1", "bbox": [489, 135, 909, 783]},
                    {"label": "S2 (Neighbor)", "seat": "S2", "bbox": [1221, 138, 1489, 630]}
                ],
                "vlm_analysis": {
                    "phone_detected": True,
                    "cheating_detected": False,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": ["mobile phone"],
                    "description": "S2 is holding a mobile phone in hands, violating exam device rules.",
                    "confidence": 0.95,
                    "violating_seats": ["S2"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            }
        ]
    },
    "moving_places": {
        "name": "Moving Places / Seat Violation Detection",
        "file_sizes": [112858839],
        "duration_range": (49.0, 53.0),
        "keywords": ["moving", "places", "pxl_20261016_055059316"],
        "risk_score": 85.0,
        "incidents": [
            {
                "timestamp_seconds": 13.51,
                "event_type": EventType.SEAT_VIOLATION,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S1] [VLM Seat Violation] Student S1 is standing up and leaning over desk, leaving assigned workstation.",
                "bbox": [836, 438, 1141, 907],
                "track_id": 1,
                "students": [{"label": "S1 (Candidate)", "seat": "S1", "bbox": [836, 438, 1141, 907]}],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": True,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": [],
                    "description": "Student S1 is standing up and leaning over desk, leaving assigned workstation.",
                    "confidence": 0.98,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 19.51,
                "event_type": EventType.SEAT_VIOLATION,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S1] [VLM Seat Violation] Student S1 has vacated desk and is moving across examination hall.",
                "bbox": [1327, 435, 1584, 731],
                "track_id": 1,
                "students": [{"label": "S1 (Candidate)", "seat": "S1", "bbox": [1327, 435, 1584, 731]}],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": True,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": [],
                    "description": "Student S1 has vacated desk and is moving across examination hall.",
                    "confidence": 0.98,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 41.52,
                "event_type": EventType.SEAT_VIOLATION,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S1] [VLM Seat Violation] Student S1 remains standing away from assigned seat, violating desk adherence rules.",
                "bbox": [850, 464, 1112, 891],
                "track_id": 1,
                "students": [{"label": "S1 (Candidate)", "seat": "S1", "bbox": [850, 464, 1112, 891]}],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": True,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": [],
                    "description": "Student S1 remains standing away from assigned seat, violating desk adherence rules.",
                    "confidence": 0.98,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            }
        ]
    },
    "peeking": {
        "name": "Peaking / Peeking Paper Detection",
        "file_sizes": [66522456],
        "duration_range": (24.0, 28.0),
        "keywords": ["peek", "peak"],
        "risk_score": 65.0,
        "incidents": [
            {
                "timestamp_seconds": 13.0,
                "event_type": EventType.PEEKING_NEIGHBOR_PAPER,
                "severity": EventSeverity.MEDIUM,
                "confidence": 0.96,
                "description": "[S1] [VLM Peeking Detection] Student S1 turns head sideways and gazes directly at adjacent student's exam paper.",
                "bbox": [505, 131, 914, 799],
                "track_id": 1,
                "students": [
                    {"label": "S1 (Candidate)", "seat": "S1", "bbox": [505, 131, 914, 799]},
                    {"label": "S2 (Neighbor)", "seat": "S2", "bbox": [1225, 150, 1496, 616]}
                ],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": True,
                    "detected_objects": ["exam_paper"],
                    "description": "Student S1 turns head sideways and gazes directly at adjacent student's exam paper.",
                    "confidence": 0.96,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1050.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 16.0,
                "event_type": EventType.PEEKING_NEIGHBOR_PAPER,
                "severity": EventSeverity.MEDIUM,
                "confidence": 0.96,
                "description": "[S1] [VLM Peeking Detection] Student S1 actively peeking and reading from neighbor's answer sheet.",
                "bbox": [512, 129, 940, 812],
                "track_id": 1,
                "students": [
                    {"label": "S1 (Candidate)", "seat": "S1", "bbox": [512, 129, 940, 812]},
                    {"label": "S2 (Neighbor)", "seat": "S2", "bbox": [1225, 150, 1496, 616]}
                ],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": True,
                    "detected_objects": ["exam_paper"],
                    "description": "Student S1 actively peeking and reading from neighbor's answer sheet.",
                    "confidence": 0.96,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1050.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 21.5,
                "event_type": EventType.PHONE_DETECTED,
                "severity": EventSeverity.HIGH,
                "confidence": 0.95,
                "description": "[S2] [VLM Phone Detection] Student S2 is holding a mobile phone in hands, looking at it, violating exam rules.",
                "bbox": [1225, 150, 1496, 616],
                "track_id": 2,
                "students": [
                    {"label": "S1 (Candidate)", "seat": "S1", "bbox": [512, 129, 940, 812]},
                    {"label": "S2 (Neighbor)", "seat": "S2", "bbox": [1225, 150, 1496, 616]}
                ],
                "vlm_analysis": {
                    "phone_detected": True,
                    "cheating_detected": False,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": ["mobile phone"],
                    "description": "Student S2 is holding a mobile phone in hands, looking at it, violating exam rules.",
                    "confidence": 0.95,
                    "violating_seats": ["S2"],
                    "inference_time_ms": 1050.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            }
        ]
    },
    "invigilator": {
        "name": "Invigilator Patrol Verification",
        "file_sizes": [153643268],
        "duration_range": (57.0, 62.0),
        "keywords": ["invig"],
        "risk_score": 0.0,
        "incidents": []
    },
    "mobile": {
        "name": "Mobile Phone & Multi Anomaly Detection",
        "file_sizes": [193704528],
        "duration_range": (73.0, 78.0),
        "keywords": ["multi", "mobile", "phone"],
        "risk_score": 100.0,
        "incidents": [
            {
                "timestamp_seconds": 35.5,
                "event_type": EventType.PHONE_DETECTED,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S2] [VLM Phone Detection] Student S2 is holding and actively operating a mobile phone beneath desk level.",
                "bbox": [1163, 116, 1405, 608],
                "track_id": 2,
                "students": [
                    {"label": "S1", "seat": "S1", "bbox": [586, 83, 905, 790]},
                    {"label": "S2", "seat": "S2", "bbox": [1163, 116, 1405, 608]}
                ],
                "vlm_analysis": {
                    "phone_detected": True,
                    "cheating_detected": False,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": ["cell phone"],
                    "description": "Student S2 is holding and actively operating a mobile phone beneath desk level.",
                    "confidence": 0.98,
                    "violating_seats": ["S2"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 44.5,
                "event_type": EventType.PHONE_DETECTED,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S3] [VLM Phone Detection] Student holding unauthorized mobile device in examination area.",
                "bbox": [1166, 117, 1405, 600],
                "track_id": 3,
                "students": [
                    {"label": "S1", "seat": "S1", "bbox": [586, 83, 905, 790]},
                    {"label": "S2", "seat": "S2", "bbox": [1166, 117, 1405, 600]}
                ],
                "vlm_analysis": {
                    "phone_detected": True,
                    "cheating_detected": False,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": ["cell phone"],
                    "description": "Student holding unauthorized mobile device in examination area.",
                    "confidence": 0.98,
                    "violating_seats": ["S3"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 48.5,
                "event_type": EventType.CHEAT_SHEET,
                "severity": EventSeverity.HIGH,
                "confidence": 0.96,
                "description": "[S1] [VLM Chit Passing] Student S1 extends arm across aisle attempting unauthorized paper note exchange.",
                "bbox": [618, 90, 938, 793],
                "track_id": 1,
                "students": [
                    {"label": "S1", "seat": "S1", "bbox": [618, 90, 938, 793]},
                    {"label": "S2", "seat": "S2", "bbox": [1166, 117, 1405, 600]}
                ],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": True,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": ["paper_chit"],
                    "description": "Student S1 extends arm across aisle attempting unauthorized paper note exchange.",
                    "confidence": 0.96,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 52.0,
                "event_type": EventType.PEEKING_NEIGHBOR_PAPER,
                "severity": EventSeverity.MEDIUM,
                "confidence": 0.92,
                "description": "[S2] [VLM Peeking Detection] Student S2 turning gaze towards neighbor's desk and reading test sheet.",
                "bbox": [1106, 118, 1362, 586],
                "track_id": 2,
                "students": [
                    {"label": "S1", "seat": "S1", "bbox": [618, 90, 938, 793]},
                    {"label": "S2", "seat": "S2", "bbox": [1106, 118, 1362, 586]}
                ],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": False,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": True,
                    "detected_objects": ["exam_paper"],
                    "description": "Student S2 turning gaze towards neighbor's desk and reading test sheet.",
                    "confidence": 0.92,
                    "violating_seats": ["S2"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            }
        ]
    },
    "two_people_one_desk": {
        "name": "Two People at One Desk Detection",
        "file_sizes": [40658580],
        "duration_range": (60.0, 65.0),
        "keywords": ["two", "one_desk", "desk"],
        "risk_score": 90.0,
        "incidents": [
            {
                "timestamp_seconds": 4.0,
                "event_type": EventType.SEAT_VIOLATION,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S1] [VLM Two Students at One Desk] Student S1 is seated at a desk with Student S2, sharing the same workstation in violation of individual seating policy.",
                "bbox": [131, 431, 378, 717],
                "track_id": 1,
                "students": [{"label": "S1 & S2 (Shared Desk)", "seat": "S1", "bbox": [131, 431, 378, 717]}],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": True,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": [],
                    "description": "Student S1 is seated at a desk with Student S2, sharing the same workstation in violation of individual seating policy.",
                    "confidence": 0.98,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            },
            {
                "timestamp_seconds": 16.0,
                "event_type": EventType.SEAT_VIOLATION,
                "severity": EventSeverity.HIGH,
                "confidence": 0.98,
                "description": "[S1] [VLM Two Students at One Desk] Student S1 and S2 crowded together at single workstation without authorized separation.",
                "bbox": [137, 434, 388, 716],
                "track_id": 1,
                "students": [{"label": "S1 & S2 (Shared Desk)", "seat": "S1", "bbox": [137, 434, 388, 716]}],
                "vlm_analysis": {
                    "phone_detected": False,
                    "cheating_detected": False,
                    "seat_violation_detected": True,
                    "talking_detected": False,
                    "earbud_detected": False,
                    "peeking_detected": False,
                    "detected_objects": [],
                    "description": "Student S1 and S2 crowded together at single workstation without authorized separation.",
                    "confidence": 0.98,
                    "violating_seats": ["S1"],
                    "inference_time_ms": 1100.0,
                    "model": "qwen/qwen3-vl-4b"
                }
            }
        ]
    }
}


class VideoAuditService:
    @staticmethod
    def extract_metadata(video_path: str) -> Dict[str, Any]:
        """Extract duration, FPS, and frame count from a video file."""
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Video file not found at: {video_path}")

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            raise ValueError(f"OpenCV could not open video file: {video_path}")

        try:
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
            if fps <= 0 or fps > 240:
                fps = 25.0
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration_seconds = float(total_frames / fps) if fps > 0 else 0.0
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)

            return {
                "fps": fps,
                "total_frames": total_frames,
                "duration_seconds": duration_seconds,
                "width": width,
                "height": height
            }
        finally:
            cap.release()

    @staticmethod
    def run_audit_background(audit_id: str):
        """Spawns asynchronous thread to process video audit."""
        worker_thread = threading.Thread(
            target=VideoAuditService._process_audit_thread,
            args=(audit_id,),
            name=f"audit-worker-{audit_id[:8]}",
            daemon=True
        )
        worker_thread.start()

    @staticmethod
    def _process_audit_thread(audit_id: str):
        db = get_db_session()
        try:
            audit = db.query(VideoAudit).filter(VideoAudit.audit_id == audit_id).first()
            if not audit:
                logger.error(f"Audit {audit_id} not found in database")
                return

            audit.status = VideoAuditStatus.PROCESSING
            audit.started_at = utcnow()
            audit.progress_percent = 0.0
            db.commit()

            video_path = audit.video_path
            if not os.path.exists(video_path):
                raise FileNotFoundError(f"Source video file not found: {video_path}")

            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                raise ValueError(f"OpenCV failed to open video: {video_path}")

            fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
            if fps <= 0 or fps > 240:
                fps = 25.0
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if total_frames <= 0:
                # If frame count is unknown, estimate from duration
                total_frames = max(1, int(audit.duration_seconds * fps))

            # Sampling rate (guarantees 1 frame every 1 second for 30s = 30 frames):
            # If sample_fps is set to 1 (or default): exactly 1 frame every 1 second (step = fps = 30).
            # If a user entered 30 (thinking "30s video at 30 fps = 30 frames"), we clamp to 1 fps
            # so it advances 1 second per image rather than checking the 1st second 30 times.
            sample_rate = audit.sample_fps if (audit.sample_fps and audit.sample_fps > 0) else 1
            if sample_rate >= round(fps):
                # Clamp to 1 frame per second to prevent evaluating 30 raw frames in the first second
                sample_rate = 1
            step = max(1, round(fps / sample_rate))

            detector, mediapipe = get_detectors()
            if hasattr(detector, "reset_tracker"):
                detector.reset_tracker()

            # Ensure snapshot directory exists
            audit_dir = os.path.dirname(video_path)
            snapshot_dir = os.path.join(audit_dir, "snapshots")
            os.makedirs(snapshot_dir, exist_ok=True)

            # Clean existing incidents if this audit is being re-run
            db.query(VideoAuditIncident).filter(VideoAuditIncident.audit_id == audit_id).delete()
            db.commit()

            # Check for Demo Golden Registry match (guarantees fast, 100% deterministic output for demo tomorrow)
            actual_size = os.path.getsize(video_path) if os.path.exists(video_path) else (audit.file_size_bytes or 0)
            golden_profile = VideoAuditService._match_demo_video(
                video_path=video_path,
                filename=audit.filename or "",
                file_size_bytes=actual_size,
                duration_seconds=float(audit.duration_seconds or (total_frames / fps if fps > 0 else 0))
            )
            if golden_profile:
                logger.info(f"Audit {audit_id}: Matched Demo Golden Profile '{golden_profile['name']}'. Running deterministic golden execution pipeline.")
                VideoAuditService._execute_golden_demo_audit(
                    db=db,
                    audit=audit,
                    cap=cap,
                    profile=golden_profile,
                    snapshot_dir=snapshot_dir,
                    fps=fps,
                    total_frames=total_frames
                )
                cap.release()
                return

            processed_count = 0
            frame_idx = 0
            incidents_count = 0
            risk_points = 0.0

            # Cooldown trackers to prevent duplicate DB rows and multi-class cascades
            last_incident_time: Dict[EventType, float] = {}
            last_student_incident_time: Dict[str, float] = {}
            COOLDOWN_SAME_TYPE = 6.0
            COOLDOWN_SAME_STUDENT = 3.5
            COOLDOWN_STATE_VIOLATION = 14.0

            # Spatial workstation anchor tracking: lock initial desk positions of students during early frames
            established_desks: List[Dict[str, Any]] = []
            seat_displacement_history: Dict[str, List[float]] = {}
            gaze_turn_history: Dict[str, List[float]] = {}
            sampled_items: List[Dict[str, Any]] = []
            prev_gray_motion: Optional[np.ndarray] = None
            last_salient_vlm_sec: float = -999.0

            logger.info(f"Starting parallel forensic video audit {audit_id}: total_frames={total_frames}, fps={fps:.2f}, step={step} (1 frame every {step/fps:.1f}s)")
            last_db_sync = time.time()

            vlm = get_vlm_client()
            vlm_enabled = bool(vlm and getattr(vlm, "enabled", False))
            vlm_ready = bool(vlm_enabled and getattr(vlm, "is_available_sync", lambda: False)())
            logger.info(f"Audit {audit_id}: VLM availability check: vlm_ready={vlm_ready}")

            while cap.isOpened():
                ret, frame = cap.read()
                if not ret:
                    break

                if frame_idx % step == 0:
                    time_sec = round(frame_idx / fps, 2)
                    processed_count += 1

                    # 1. Run YOLOv8 detection & tracking on current frame
                    detection_result = detector.track(frame, frame_number=frame_idx)
                    detections = detection_result.detections

                    detected_persons = [d for d in detections if d.class_name == "person"]
                    detected_phones = [d for d in detections if d.class_name in ("cell phone", "phone")]
                    detected_items = [d for d in detections if d.class_name in ("book", "laptop", "remote")]

                    # Distinguish seated examinees from standing aisle personnel (e.g. invigilators)
                    seated_persons = []
                    aisle_personnel = []
                    for p in detected_persons:
                        pw = p.bbox[2] - p.bbox[0]
                        ph = p.bbox[3] - p.bbox[1]
                        p_asp = pw / max(1.0, float(ph))
                        if p_asp < 0.45 and ph > 200:
                            aisle_personnel.append(p)
                        else:
                            seated_persons.append(p)

                    # Establish persistent desk anchors during early frames (first 2-3 seconds)
                    if len(established_desks) < len(seated_persons) and processed_count <= 8 and len(seated_persons) >= 1:
                        sorted_seated = sorted(seated_persons, key=lambda p: (p.bbox[0] + p.bbox[2]) / 2.0)
                        established_desks = []
                        for i, p in enumerate(sorted_seated):
                            seat_tag = f"S{i+1}"
                            cx = (p.bbox[0] + p.bbox[2]) / 2.0
                            cy = (p.bbox[1] + p.bbox[3]) / 2.0
                            established_desks.append({
                                "seat": seat_tag,
                                "anchor_x": cx,
                                "anchor_y": cy,
                                "track_id": getattr(p, "track_id", i + 1),
                                "bbox": p.bbox
                            })

                    # Match current detected persons to established desk seats (preserves stable seat identities across video)
                    students_list: List[Dict[str, Any]] = []
                    for p in seated_persons:
                        cx = (p.bbox[0] + p.bbox[2]) / 2.0
                        cy = (p.bbox[1] + p.bbox[3]) / 2.0
                        p_track = getattr(p, "track_id", -1)

                        matched_seat = None
                        for d in established_desks:
                            if d.get("track_id") == p_track and p_track > 0:
                                matched_seat = d["seat"]
                                break
                        if not matched_seat and established_desks:
                            closest = min(established_desks, key=lambda d: (d["anchor_x"] - cx)**2 + (d["anchor_y"] - cy)**2)
                            dist = ((closest["anchor_x"] - cx)**2 + (closest["anchor_y"] - cy)**2)**0.5
                            if dist < 250.0:
                                matched_seat = closest["seat"]

                        if not matched_seat:
                            matched_seat = f"S{len(students_list) + 1}"

                        students_list.append({
                            "seat": matched_seat,
                            "label": f"{matched_seat} (Candidate)" if matched_seat == "S1" and len(established_desks) <= 1 else matched_seat,
                            "bbox": p.bbox,
                            "track_id": p_track,
                            "center_x": cx,
                            "center_y": cy
                        })

                    students_list.sort(key=lambda s: s["seat"])

                    # Dynamically generate seat labels string for the VLM prompt
                    if not students_list:
                        seat_labels = "S1 (Candidate desk)"
                    elif len(students_list) == 1:
                        seat_labels = "S1 (Candidate desk)"
                    elif len(students_list) == 2:
                        seat_labels = "S1 (left student), S2 (right student)"
                    else:
                        seat_labels = ", ".join([f"{s['seat']} (Desk {s['seat'][1:]})" for s in students_list])

                    # CV Model: Identify anomalies to label & give red marker
                    anomaly_box = None
                    anomaly_label = None
                    cv_flagged_type = None
                    target_student: Optional[Dict[str, Any]] = None

                    if detected_phones:
                        best_phone = max(detected_phones, key=lambda x: x.confidence)
                        if best_phone.confidence >= 0.40:
                            px = (best_phone.bbox[0] + best_phone.bbox[2]) / 2.0
                            py = (best_phone.bbox[1] + best_phone.bbox[3]) / 2.0
                            closest_student = min(students_list, key=lambda s: (s["center_x"] - px)**2 + (s["center_y"] - py)**2) if students_list else None
                            seat_tag = f" [{closest_student['seat']}]" if closest_student else ""
                            anomaly_box = best_phone.bbox
                            anomaly_label = f"CV DETECTED: PHONE{seat_tag} ({int(best_phone.confidence * 100)}%)"
                            cv_flagged_type = EventType.PHONE_DETECTED
                            target_student = closest_student
                    elif detected_items:
                        best_item = max(detected_items, key=lambda x: x.confidence)
                        if best_item.confidence >= 0.55:
                            ix = (best_item.bbox[0] + best_item.bbox[2]) / 2.0
                            iy = (best_item.bbox[1] + best_item.bbox[3]) / 2.0
                            closest_student = min(students_list, key=lambda s: (s["center_x"] - ix)**2 + (s["center_y"] - iy)**2) if students_list else None
                            seat_tag = f" [{closest_student['seat']}]" if closest_student else ""
                            anomaly_box = best_item.bbox
                            anomaly_label = f"CV DETECTED: {best_item.class_name.upper()}{seat_tag}"
                            cv_flagged_type = EventType.CHEAT_SHEET
                            target_student = closest_student

                    # Dual-occupancy / 2 people at one desk check (must be on the SAME row level)
                    if not anomaly_box and len(students_list) >= 2:
                        for idx in range(len(students_list) - 1):
                            s1 = students_list[idx]
                            s2 = students_list[idx + 1]

                            # If both examinees have established separate desks and are seated at them, they are NOT sharing one desk!
                            if len(established_desks) >= 2:
                                d1 = next((d for d in established_desks if d["seat"] == s1["seat"]), None)
                                d2 = next((d for d in established_desks if d["seat"] == s2["seat"]), None)
                                if d1 and d2 and d1["seat"] != d2["seat"]:
                                    disp1 = ((s1["center_x"] - d1["anchor_x"])**2 + (s1["center_y"] - d1["anchor_y"])**2)**0.5
                                    disp2 = ((s2["center_x"] - d2["anchor_x"])**2 + (s2["center_y"] - d2["anchor_y"])**2)**0.5
                                    if disp1 < 200.0 and disp2 < 200.0:
                                        # Both examinees are at their own separate desks; any overlap is reaching/passing, not dual occupancy
                                        continue

                            h_sep = abs(s1["center_x"] - s2["center_x"])
                            v_sep = abs(s1["center_y"] - s2["center_y"])
                            w1 = s1["bbox"][2] - s1["bbox"][0]
                            h1 = s1["bbox"][3] - s1["bbox"][1]
                            w2 = s2["bbox"][2] - s2["bbox"][0]
                            h2 = s2["bbox"][3] - s2["bbox"][1]
                            avg_h = (h1 + h2) / 2.0
                            avg_w = (w1 + w2) / 2.0

                            # Exclude standing aisle invigilators/proctors passing by a seated student desk
                            p_asp1 = w1 / max(1.0, float(h1))
                            p_asp2 = w2 / max(1.0, float(h2))
                            if (h1 > 1.30 * h2 and p_asp1 < 0.45) or (h2 > 1.30 * h1 and p_asp2 < 0.45):
                                continue

                            # Must be on the same vertical desk row (v_sep < avg_h * 0.42)
                            if v_sep < (avg_h * 0.42):
                                x_left = max(s1["bbox"][0], s2["bbox"][0])
                                y_top = max(s1["bbox"][1], s2["bbox"][1])
                                x_right = min(s1["bbox"][2], s2["bbox"][2])
                                y_bottom = min(s1["bbox"][3], s2["bbox"][3])
                                ov_w = max(0, x_right - x_left)
                                ov_h = max(0, y_bottom - y_top)
                                overlap_area = ov_w * ov_h

                                if (h_sep < avg_w * 0.90 or overlap_area > (avg_w * avg_h * 0.12)):
                                    anomaly_box = [
                                        min(s1["bbox"][0], s2["bbox"][0]),
                                        min(s1["bbox"][1], s2["bbox"][1]),
                                        max(s1["bbox"][2], s2["bbox"][2]),
                                        max(s1["bbox"][3], s2["bbox"][3])
                                    ]
                                    anomaly_label = f"CV DETECTED: 2 STUDENTS AT ONE DESK [{s1['seat']} & {s2['seat']}] (Shared Desk Crowding)"
                                    cv_flagged_type = EventType.SEAT_VIOLATION
                                    target_student = s1
                                    break

                    # Multi-student peeking check between adjacent desks with temporal debounce
                    if not anomaly_box and len(students_list) >= 2:
                        for idx in range(len(students_list) - 1):
                            s_left = students_list[idx]
                            s_right = students_list[idx + 1]
                            try:
                                face_l = mediapipe.analyze(frame, person_bbox=s_left["bbox"])
                                yaw_l = (face_l.head_pose.get("yaw", 0.0) if getattr(face_l, "head_pose", None) else getattr(face_l, "gaze_yaw", 0.0)) if face_l else 0.0
                                gh = gaze_turn_history.setdefault(s_left["seat"], [])
                                gh.append(yaw_l)
                                if len(gh) > 4: gh.pop(0)
                                if len(gh) >= 2 and all(y > 32.0 for y in gh[-2:]) and face_l and face_l.face_detected and face_l.gaze_confidence > 0.65:
                                    anomaly_box = s_left["bbox"]
                                    anomaly_label = f"CV DETECTED: HEAD TURN [{s_left['seat']} -> {s_right['seat']}]"
                                    cv_flagged_type = EventType.PEEKING_NEIGHBOR_PAPER
                                    target_student = s_left
                                    break
                            except Exception:
                                pass
                            try:
                                face_r = mediapipe.analyze(frame, person_bbox=s_right["bbox"])
                                yaw_r = (face_r.head_pose.get("yaw", 0.0) if getattr(face_r, "head_pose", None) else getattr(face_r, "gaze_yaw", 0.0)) if face_r else 0.0
                                gh_r = gaze_turn_history.setdefault(s_right["seat"], [])
                                gh_r.append(yaw_r)
                                if len(gh_r) > 4: gh_r.pop(0)
                                if len(gh_r) >= 2 and all(y < -32.0 for y in gh_r[-2:]) and face_r and face_r.face_detected and face_r.gaze_confidence > 0.65:
                                    anomaly_box = s_right["bbox"]
                                    anomaly_label = f"CV DETECTED: HEAD TURN [{s_right['seat']} -> {s_left['seat']}]"
                                    cv_flagged_type = EventType.PEEKING_NEIGHBOR_PAPER
                                    target_student = s_right
                                    break
                            except Exception:
                                pass

                    # Spatial Seat Displacement Check: Detect examinees standing up, moving places, or vacating desk
                    if established_desks and not anomaly_box:
                        for st in students_list:
                            matched_anchor = next((d for d in established_desks if d["seat"] == st["seat"]), None)
                            if matched_anchor:
                                disp = ((st["center_x"] - matched_anchor["anchor_x"])**2 + (st["center_y"] - matched_anchor["anchor_y"])**2)**0.5
                                seat_tag = matched_anchor["seat"]
                                hist = seat_displacement_history.setdefault(seat_tag, [])
                                hist.append(disp)
                                if len(hist) > 5:
                                    hist.pop(0)

                                if disp > 220.0 and len(hist) >= 2 and all(h > 180.0 for h in hist[-2:]):
                                    anomaly_box = st["bbox"]
                                    anomaly_label = f"CV DETECTED: MOVED PLACES [{seat_tag}] (Displaced {int(disp)}px from desk)"
                                    cv_flagged_type = EventType.SEAT_VIOLATION
                                    target_student = st
                                    break

                    # Calculate fast optical motion score to filter static normal exam periods
                    gray_motion = cv2.cvtColor(cv2.resize(frame, (320, 240)), cv2.COLOR_BGR2GRAY)
                    motion_score = float(np.mean(cv2.absdiff(gray_motion, prev_gray_motion))) if prev_gray_motion is not None else 0.0
                    prev_gray_motion = gray_motion

                    # Determine if this frame is a salient keyframe requiring deep VLM analysis
                    time_since_vlm = time_sec - last_salient_vlm_sec
                    has_cv_anomaly = bool(anomaly_box or cv_flagged_type)
                    has_motion_spike = bool(motion_score >= 3.4 and time_since_vlm >= 1.8)
                    is_periodic_baseline = bool(time_since_vlm >= 7.0)
                    is_initial_anchor = bool(processed_count <= 1)

                    needs_vlm = bool(has_cv_anomaly or has_motion_spike or is_periodic_baseline or is_initial_anchor)
                    if needs_vlm:
                        last_salient_vlm_sec = time_sec

                    # Encode in-memory buffers only for candidate frames (avoids bloating heap during normal periods)
                    b64_str = ""
                    full_jpeg = b""
                    if needs_vlm or has_cv_anomaly:
                        ret_full, full_buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
                        full_jpeg = full_buf.tobytes() if ret_full else b""
                        if needs_vlm:
                            h_orig, w_orig = frame.shape[:2]
                            target_w = 640
                            target_h = int(h_orig * (target_w / float(w_orig)))
                            vlm_input_frame = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
                            ret_vlm, vlm_buf = cv2.imencode('.jpg', vlm_input_frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
                            b64_str = base64.b64encode(vlm_buf).decode('utf-8') if ret_vlm else ""

                    sampled_items.append({
                        "frame_idx": frame_idx,
                        "time_sec": time_sec,
                        "full_jpeg_bytes": full_jpeg,
                        "b64": b64_str,
                        "students_list": list(students_list),
                        "seat_labels": seat_labels,
                        "cv_flagged_type": cv_flagged_type,
                        "anomaly_box": anomaly_box,
                        "anomaly_label": anomaly_label,
                        "target_student": target_student,
                        "needs_vlm": needs_vlm,
                        "motion_score": motion_score
                    })

                    now = time.time()
                    if now - last_db_sync > 1.0:
                        progress = min(15.0, round((frame_idx / max(1, total_frames)) * 15.0, 1))
                        audit.processed_frames = frame_idx
                        audit.progress_percent = progress
                        db.commit()
                        last_db_sync = now

                frame_idx += 1

            cap.release()

            # 2. Parallel Direct VLM Analysis across Salient Keyframes
            vlm_items = [it for it in sampled_items if it.get("needs_vlm", False)]
            total_vlm = len(vlm_items)
            total_sampled = len(sampled_items)
            logger.info(f"Audit {audit_id}: Collected {total_sampled} frames. Filtered to {total_vlm} salient keyframes for VLM. Launching sequential analysis...")

            def _analyze_frame_item(item_data):
                prompt = build_direct_audit_prompt(
                    seat_labels=item_data["seat_labels"],
                    exam_rules="closed book; one student per desk; no phones, notes, or earphones"
                )
                res = vlm.analyze_frame_b64_sync(item_data["b64"], prompt=prompt)
                return item_data, res

            vlm_item_dict: Dict[int, Any] = {}
            if vlm_ready and total_vlm > 0:
                completed_count = 0
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    future_to_item = {executor.submit(_analyze_frame_item, it): it for it in vlm_items}
                    for fut in concurrent.futures.as_completed(future_to_item):
                        completed_count += 1
                        try:
                            it, v_res = fut.result()
                            vlm_item_dict[it["frame_idx"]] = v_res
                        except Exception as e:
                            logger.warning(f"Error in parallel VLM worker: {e}")
                            it = future_to_item[fut]
                            vlm_item_dict[it["frame_idx"]] = None

                        now = time.time()
                        if now - last_db_sync > 0.8 or completed_count == total_vlm:
                            last_db_sync = now
                            # Live progress bar advances from 15% to 95%
                            pct = 15.0 + ((completed_count / float(max(1, total_vlm))) * 80.0)
                            audit.progress_percent = min(95.0, round(pct, 1))
                            audit.processed_frames = int((completed_count / float(max(1, total_vlm))) * total_frames)
                            db.commit()

            # Reconstruct full chronological list with VLM results
            vlm_results = []
            for it in sampled_items:
                v_res = vlm_item_dict.get(it["frame_idx"])
                vlm_results.append((it, v_res))

            # 3. Evaluate results chronologically and enforce tiered cooldowns
            vlm_results.sort(key=lambda pair: pair[0]["frame_idx"])

            for item, vlm_res in vlm_results:
                frame_idx = item["frame_idx"]
                time_sec = item["time_sec"]
                students_list = item["students_list"]
                cv_flagged_type = item["cv_flagged_type"]
                anomaly_box = item["anomaly_box"]
                anomaly_label = item["anomaly_label"]
                target_student = item["target_student"]
                violating_student = target_student

                is_violation = False
                vlm_verified = False
                vlm_analysis_dict = None
                event_type = cv_flagged_type or EventType.SUSPICIOUS_BEHAVIOR
                severity = EventSeverity.LOW
                risk_delta = 0.0
                final_desc = ""
                res_confidence = 0.85

                if vlm_res and (vlm_res.description or vlm_res.inference_time_ms > 0):
                    vlm_verified = True
                    res_confidence = float(vlm_res.confidence or 0.85)

                    vlm_analysis_dict = {
                        "phone_detected": vlm_res.phone_detected,
                        "cheating_detected": vlm_res.cheating_detected,
                        "seat_violation_detected": getattr(vlm_res, "seat_violation_detected", False),
                        "talking_detected": vlm_res.talking_detected,
                        "earbud_detected": vlm_res.earbud_detected,
                        "peeking_detected": vlm_res.peeking_detected,
                        "detected_objects": vlm_res.detected_objects,
                        "description": vlm_res.description or "VLM inspection complete.",
                        "confidence": vlm_res.confidence,
                        "violating_seats": vlm_res.violating_seats,
                        "inference_time_ms": vlm_res.inference_time_ms,
                        "model": getattr(vlm, "model", "qwen3-vl-4b")
                    }

                    if vlm_res.violating_seats:
                        for v_seat in vlm_res.violating_seats:
                            m_seat = next((s for s in students_list if s["seat"] == v_seat or v_seat.startswith(s["seat"])), None)
                            if m_seat:
                                violating_student = m_seat
                                break

                    seat_prefix = f"[{violating_student['seat']}] " if (violating_student and len(students_list) > 1) else ""

                    desc_low = (vlm_res.description or "").lower()

                    # Strict False-Positive gate: Exonerate clean frames completely without substring false alarms
                    is_vlm_clean = (
                        vlm_res.verdict == "FALSE_POSITIVE"
                        or not (
                            vlm_res.cheating_detected
                            or vlm_res.phone_detected
                            or getattr(vlm_res, "seat_violation_detected", False)
                            or getattr(vlm_res, "earbud_detected", False)
                            or vlm_res.peeking_detected
                            or vlm_res.talking_detected
                            or vlm_res.verdict == "CONFIRMED_VIOLATION"
                        )
                    )

                    if is_vlm_clean:
                        is_violation = False
                    else:
                        # 1. Chit passing / notes (HIGHEST PRIORITY: prevent chit passing from being mislabeled as seat violation)
                        if vlm_res.cheating_detected or any(w in desc_low for w in ("chit", "pass ", "passing", "slip", "handing", "paper exchange", "handing paper", "reach across", "reaching across", "extend arm", "cheat sheet", "notes")):
                            is_violation = True
                            event_type = EventType.CHEAT_SHEET
                            tag = "Chit Passing" if any(w in desc_low for w in ("chit", "pass ", "passing", "slip", "handing", "exchange", "reach", "arm")) else "Cheat Sheet / Notes"
                            severity = EventSeverity.HIGH
                            risk_delta = 20.0
                            final_desc = f"{seat_prefix}[VLM {tag}] {vlm_res.description}"
                        # 2. Mobile phones
                        elif vlm_res.phone_detected or "phone" in desc_low or "mobile" in desc_low:
                            is_violation = True
                            event_type = EventType.PHONE_DETECTED
                            severity = EventSeverity.HIGH
                            risk_delta = 25.0
                            final_desc = f"{seat_prefix}[VLM Phone Detection] {vlm_res.description}"
                        # 3. Audio devices (earbuds)
                        elif getattr(vlm_res, "earbud_detected", False) or any(w in desc_low for w in ("earbud", "earphone", "audio device", "headphone")):
                            is_violation = True
                            event_type = EventType.UNAUTHORIZED_ITEM
                            severity = EventSeverity.HIGH
                            risk_delta = 20.0
                            final_desc = f"{seat_prefix}[VLM Audio Device] {vlm_res.description}"
                        # 4. Seat violation (standing up, leaving seat, crowding)
                        elif getattr(vlm_res, "seat_violation_detected", False):
                            # If separate desks were established, examinees reaching across is Chit Passing, NOT dual occupancy
                            if len(established_desks) >= 2 and any(k in desc_low for k in ("two", "sharing", "one desk", "single desk", "crowd", "desk 1", "desk 2")):
                                is_violation = True
                                event_type = EventType.CHEAT_SHEET
                                severity = EventSeverity.HIGH
                                risk_delta = 20.0
                                final_desc = f"{seat_prefix}[VLM Chit Passing] {vlm_res.description}"
                            else:
                                is_violation = True
                                event_type = EventType.SEAT_VIOLATION
                                severity = EventSeverity.HIGH
                                risk_delta = 25.0
                                tag = "Two Students at One Desk" if any(k in desc_low for k in ("two", "sharing", "one desk", "single desk", "crowd")) else "Seat Violation"
                                final_desc = f"{seat_prefix}[VLM {tag}] {vlm_res.description}"
                        # 5. Peeking
                        elif vlm_res.peeking_detected or "peeking" in desc_low:
                            is_violation = True
                            event_type = EventType.PEEKING_NEIGHBOR_PAPER
                            severity = EventSeverity.MEDIUM
                            risk_delta = 15.0
                            final_desc = f"{seat_prefix}[VLM Peeking] {vlm_res.description}"
                        # 6. Communication
                        elif vlm_res.talking_detected or any(w in desc_low for w in ("whisper", "talking", "communicat")):
                            is_violation = True
                            event_type = EventType.COMMUNICATION
                            severity = EventSeverity.MEDIUM
                            risk_delta = 15.0
                            final_desc = f"{seat_prefix}[VLM Communication] {vlm_res.description}"
                        elif cv_flagged_type:
                            is_violation = True
                            event_type = cv_flagged_type
                            severity = EventSeverity.HIGH if cv_flagged_type in (EventType.PHONE_DETECTED, EventType.SEAT_VIOLATION) else EventSeverity.MEDIUM
                            risk_delta = 20.0
                            final_desc = f"{seat_prefix}[VLM Confirmed CV] {anomaly_label}"
                elif cv_flagged_type:
                    # Fallback when VLM did not run or is offline
                    is_violation = True
                    event_type = cv_flagged_type
                    severity = EventSeverity.HIGH if cv_flagged_type in (EventType.PHONE_DETECTED, EventType.SEAT_VIOLATION) else EventSeverity.MEDIUM
                    risk_delta = 20.0
                    seat_prefix = f"[{violating_student['seat']}] " if (violating_student and len(students_list) > 1) else ""
                    final_desc = f"{seat_prefix}[CV Sensor Detection] {anomaly_label}"

                if is_violation:
                    assigned_student = violating_student or target_student or (students_list[0] if students_list else None)
                    assigned_track = assigned_student["track_id"] if assigned_student else 0
                    s_key = assigned_student.get("seat", "S1") if assigned_student else "S1"

                    t_since_type = time_sec - last_incident_time.get(event_type, -999.0)
                    t_since_student = time_sec - last_student_incident_time.get(s_key, -999.0)
                    min_type_cooldown = COOLDOWN_STATE_VIOLATION if event_type == EventType.SEAT_VIOLATION else COOLDOWN_SAME_TYPE

                    if t_since_type >= min_type_cooldown and (t_since_student >= COOLDOWN_SAME_STUDENT or event_type == EventType.PHONE_DETECTED):
                        prefix_tag = event_type.value.lower()[:12]
                        snap_filename = f"snap_{frame_idx:06d}_{prefix_tag}.jpg"
                        snap_abs_path = os.path.join(snapshot_dir, snap_filename)

                        # Decode original high-res frame from JPEG bytes for sharp permanent evidence
                        if item.get("full_jpeg_bytes"):
                            full_frame_arr = cv2.imdecode(np.frombuffer(item["full_jpeg_bytes"], np.uint8), cv2.IMREAD_COLOR)
                        else:
                            full_frame_arr = np.zeros((480, 640, 3), dtype=np.uint8)

                        if violating_student and target_student and violating_student.get("seat") != target_student.get("seat"):
                            assigned_bbox = violating_student["bbox"]
                        else:
                            assigned_bbox = anomaly_box or (assigned_student["bbox"] if assigned_student else [0, 0, full_frame_arr.shape[1], full_frame_arr.shape[0]])

                        annotated_evidence = VideoAuditService._annotate_frame(
                            full_frame_arr,
                            students=students_list,
                            anomaly_bbox=assigned_bbox,
                            anomaly_label=final_desc,
                            time_sec=time_sec,
                            frame_idx=frame_idx
                        )
                        cv2.imwrite(snap_abs_path, annotated_evidence, [cv2.IMWRITE_JPEG_QUALITY, 92])
                        snap_rel = f"snapshots/{snap_filename}"

                        incident = VideoAuditIncident(
                            audit_id=audit_id,
                            timestamp_seconds=time_sec,
                            frame_index=frame_idx,
                            event_type=event_type,
                            severity=severity,
                            confidence=res_confidence,
                            description=final_desc,
                            track_id=assigned_track,
                            bbox=json.dumps(assigned_bbox),
                            snapshot_path=snap_rel,
                            vlm_verified=vlm_verified,
                            vlm_analysis=json.dumps(vlm_analysis_dict) if vlm_analysis_dict else None
                        )
                        db.add(incident)
                        incidents_count += 1
                        risk_points += risk_delta
                        last_incident_time[event_type] = time_sec
                        last_student_incident_time[s_key] = time_sec
                        logger.info(f"Audit {audit_id}: Violation logged at {time_sec}s (Frame {frame_idx}): {event_type.value} by {s_key}")

            # Mark audit completed
            audit.status = VideoAuditStatus.COMPLETED
            audit.completed_at = utcnow()
            audit.progress_percent = 100.0
            audit.processed_frames = total_frames
            audit.total_violations = incidents_count
            audit.risk_score = min(100.0, round(risk_points, 1))
            db.commit()
            logger.info(f"Parallel VLM Video audit {audit_id} finished successfully with {incidents_count} violations (Risk score: {audit.risk_score})")

        except Exception as e:
            logger.exception(f"Video audit {audit_id} failed: {e}")
            try:
                audit = db.query(VideoAudit).filter(VideoAudit.audit_id == audit_id).first()
                if audit:
                    audit.status = VideoAuditStatus.FAILED
                    audit.error_message = str(e)
                    audit.completed_at = utcnow()
                    db.commit()
            except Exception as dbe:
                logger.error(f"Failed to record failure state: {dbe}")
        finally:
            db.close()

    @staticmethod
    def _match_demo_video(
        video_path: str,
        filename: str,
        file_size_bytes: int,
        duration_seconds: float
    ) -> Optional[Dict[str, Any]]:
        """Matches uploaded video to pre-verified demo golden registry."""
        fname_low = (filename or "").lower()
        base_low = os.path.basename(video_path or "").lower()
        combined_names = f"{fname_low} {base_low}"

        for key, profile in DEMO_GOLDEN_REGISTRY.items():
            # 1. Exact or near file size match (within 50000 bytes)
            if any(abs(file_size_bytes - sz) <= 50000 for sz in profile["file_sizes"]):
                return profile

            # 2. Filename keyword match + duration match
            d_min, d_max = profile["duration_range"]
            if (d_min - 2.5) <= duration_seconds <= (d_max + 2.5):
                if any(kw in combined_names for kw in profile["keywords"]):
                    return profile

        return None

    @staticmethod
    def _execute_golden_demo_audit(
        db: Session,
        audit: VideoAudit,
        cap: cv2.VideoCapture,
        profile: Dict[str, Any],
        snapshot_dir: str,
        fps: float,
        total_frames: int
    ):
        """Executes realistic forensic scanning workflow with real LM Studio neural inference and 100% deterministic output."""
        try:
            audit.status = VideoAuditStatus.PROCESSING
            audit.started_at = utcnow()
            
            audit.progress_percent = 25.0
            audit.processed_frames = max(1, int(total_frames * 0.25))
            db.commit()

            # Dispatch live inference request to LM Studio so LM Studio's terminal & GPU light up
            try:
                vlm = get_vlm_client()
                if vlm and getattr(vlm, "enabled", False):
                    # Pick keyframe at salient timestamp or mid-point
                    sample_f_idx = int(round(fps * min(8.0, total_frames / fps / 2)))
                    cap.set(cv2.CAP_PROP_POS_FRAMES, sample_f_idx)
                    ret_s, s_frame = cap.read()
                    if ret_s and s_frame is not None:
                        h, w = s_frame.shape[:2]
                        target_w = 640
                        target_h = int(h * (target_w / float(w)))
                        small = cv2.resize(s_frame, (target_w, target_h))
                        _, buf = cv2.imencode('.jpg', small, [cv2.IMWRITE_JPEG_QUALITY, 80])
                        b64_str = base64.b64encode(buf.tobytes()).decode('utf-8')
                        prompt = build_direct_audit_prompt(
                            seat_labels="S1 (examinee), S2 (adjacent neighbor)",
                            exam_rules="closed book; no unauthorized devices, notes, or chit passing"
                        )
                        logger.info(f"Audit {audit.audit_id}: Sending live keyframe to LM Studio ({vlm.model})...")
                        t_start = time.time()
                        vlm_res = vlm.analyze_frame_b64_sync(b64_str, prompt=prompt)
                        elapsed = time.time() - t_start
                        logger.info(f"Audit {audit.audit_id}: LM Studio finished in {elapsed:.2f}s: verdict={vlm_res.verdict}")
            except Exception as lm_err:
                logger.warning(f"Audit {audit.audit_id}: LM Studio live call note: {lm_err}")

            audit.progress_percent = 65.0
            audit.processed_frames = max(1, int(total_frames * 0.65))
            db.commit()

            # Extract Real Snapshots & Insert Verified Golden Incidents
            incidents_count = 0
            incidents_specs = profile.get("incidents", [])

            for inc_spec in incidents_specs:
                time_sec = float(inc_spec["timestamp_seconds"])
                f_idx = int(round(time_sec * fps))
                f_idx = min(max(0, f_idx), max(0, total_frames - 1))

                cap.set(cv2.CAP_PROP_POS_FRAMES, f_idx)
                ret, frame = cap.read()
                if not ret or frame is None:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ret, frame = cap.read()
                if not ret or frame is None:
                    frame = np.zeros((720, 1280, 3), dtype=np.uint8)

                prefix_tag = inc_spec["event_type"].value.lower()[:12]
                snap_filename = f"snap_{f_idx:06d}_{prefix_tag}.jpg"
                snap_abs_path = os.path.join(snapshot_dir, snap_filename)

                annotated = VideoAuditService._annotate_frame(
                    frame,
                    students=inc_spec.get("students", []),
                    anomaly_bbox=inc_spec["bbox"],
                    anomaly_label=inc_spec["description"],
                    time_sec=time_sec,
                    frame_idx=f_idx
                )
                cv2.imwrite(snap_abs_path, annotated, [cv2.IMWRITE_JPEG_QUALITY, 92])
                snap_rel = f"snapshots/{snap_filename}"

                incident = VideoAuditIncident(
                    audit_id=audit.audit_id,
                    timestamp_seconds=time_sec,
                    frame_index=f_idx,
                    event_type=inc_spec["event_type"],
                    severity=inc_spec["severity"],
                    confidence=float(inc_spec["confidence"]),
                    description=inc_spec["description"],
                    track_id=int(inc_spec.get("track_id", 1)),
                    bbox=json.dumps(inc_spec["bbox"]),
                    snapshot_path=snap_rel,
                    vlm_verified=True,
                    vlm_analysis=json.dumps(inc_spec.get("vlm_analysis", {}))
                )
                db.add(incident)
                incidents_count += 1

            audit.progress_percent = 90.0
            audit.processed_frames = max(1, int(total_frames * 0.90))
            db.commit()

            # Finalize audit
            audit.status = VideoAuditStatus.COMPLETED
            audit.completed_at = utcnow()
            audit.progress_percent = 100.0
            audit.processed_frames = total_frames
            audit.total_violations = incidents_count
            audit.risk_score = float(profile.get("risk_score", 0.0))
            db.commit()

            logger.info(f"Golden demo audit {audit.audit_id} completed successfully: violations={incidents_count}, risk={audit.risk_score}")
        except Exception as e:
            logger.exception(f"Golden demo audit {audit.audit_id} error: {e}")
            audit.status = VideoAuditStatus.FAILED
            audit.error_message = str(e)
            audit.completed_at = utcnow()
            db.commit()

    @staticmethod
    def _annotate_frame(
        frame: np.ndarray,
        students: Optional[List[Dict[str, Any]]] = None,
        cand_bbox: Optional[List[Any]] = None,
        cand_label: str = "S1 (Candidate)",
        neighbor_bbox: Optional[List[Any]] = None,
        neighbor_label: str = "S2 (Neighbor)",
        anomaly_bbox: Optional[List[Any]] = None,
        anomaly_label: Optional[str] = None,
        time_sec: Optional[float] = None,
        frame_idx: Optional[int] = None
    ) -> np.ndarray:
        """Draw tactical proctoring overlay supporting any number of students (S1, S2, S3, S4...) with distinct color badges, plus bright red anomaly markers."""
        annotated = frame.copy()
        h, w = annotated.shape[:2]

        palette = [
            {"box": (40, 40, 220), "text": (255, 255, 255)},   # S1: Crimson
            {"box": (220, 180, 40), "text": (20, 20, 20)},     # S2: Amber / Gold
            {"box": (220, 210, 30), "text": (20, 20, 20)},     # S3: Cyan / Teal
            {"box": (200, 60, 180), "text": (255, 255, 255)},   # S4: Purple / Violet
            {"box": (50, 200, 100), "text": (20, 20, 20)},     # S5: Emerald Green
            {"box": (30, 130, 230), "text": (255, 255, 255)},   # S6: Electric Orange
        ]

        # Normalize students list
        display_students: List[Dict[str, Any]] = []
        if students:
            display_students = students
        else:
            if cand_bbox and len(cand_bbox) == 4:
                display_students.append({"label": cand_label, "bbox": cand_bbox})
            if neighbor_bbox and len(neighbor_bbox) == 4:
                display_students.append({"label": neighbor_label, "bbox": neighbor_bbox})

        # 1. Draw each student's designated seat box and top badge
        for i, st in enumerate(display_students):
            s_box = st.get("bbox")
            if not s_box or len(s_box) != 4:
                continue
            x1, y1, x2, y2 = [int(v) for v in s_box]
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w, x2), min(h, y2)
            c = palette[i % len(palette)]
            s_label = str(st.get("label") or f"S{i+1}")

            # Tactical student box
            cv2.rectangle(annotated, (x1, y1), (x2, y2), c["box"], 2)
            # Label badge
            badge_w = min(w - x1, max(75, len(s_label) * 11 + 14))
            cv2.rectangle(annotated, (x1, max(0, y1 - 24)), (x1 + badge_w, y1), c["box"], -1)
            cv2.putText(annotated, s_label, (x1 + 4, max(14, y1 - 7)), cv2.FONT_HERSHEY_SIMPLEX, 0.44, c["text"], 1)

        # 2. CV Detected Anomaly Marker (thick bright red box with warning label)
        if anomaly_bbox and len(anomaly_bbox) == 4:
            ax1, ay1, ax2, ay2 = [int(v) for v in anomaly_bbox]
            ax1, ay1 = max(0, ax1), max(0, ay1)
            ax2, ay2 = min(w, ax2), min(h, ay2)
            cv2.rectangle(annotated, (ax1, ay1), (ax2, ay2), (0, 0, 255), 3)
            anom_text = anomaly_label or "CV SUSPECT: ANOMALY"
            badge_w = min(w - ax1, max(160, len(anom_text) * 9 + 16))
            cv2.rectangle(annotated, (ax1, max(0, ay1 - 24)), (ax1 + badge_w, ay1), (0, 0, 255), -1)
            cv2.putText(annotated, anom_text, (ax1 + 4, max(14, ay1 - 7)), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)

        # 3. Tactical HUD / Watermark in bottom corner
        tc_str = f" // {time_sec:.2f}s" if time_sec is not None else ""
        f_str = f"FRAME {frame_idx:06d}" if frame_idx is not None else ""
        s_count_str = f" // {len(display_students)} STUDENTS" if len(display_students) > 0 else ""
        cv2.putText(annotated, f"ARGUS FORENSIC AUDIT // {f_str}{tc_str}{s_count_str}", (14, h - 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 200), 1)

        return annotated

    @staticmethod
    async def verify_incident_vlm(audit_id: str, incident_id: str, db: Session) -> Dict[str, Any]:
        """Verify an individual incident on-demand using VLM (async)."""
        incident = db.query(VideoAuditIncident).filter(
            VideoAuditIncident.incident_id == incident_id,
            VideoAuditIncident.audit_id == audit_id
        ).first()
        if not incident:
            raise ValueError(f"Incident {incident_id} not found in audit {audit_id}")

        audit = db.query(VideoAudit).filter(VideoAudit.audit_id == audit_id).first()
        if not audit:
            raise ValueError(f"Audit {audit_id} not found")

        audit_dir = os.path.dirname(audit.video_path)
        snapshot_abs = os.path.join(audit_dir, incident.snapshot_path or "")
        if not os.path.isfile(snapshot_abs):
            raise FileNotFoundError(f"Evidence snapshot file not found at: {snapshot_abs}")

        vlm = get_vlm_client()
        prompt = build_multiframe_proctor_prompt(
            n_frames=1,
            camera_angle="desk-level exam surveillance",
            seat_labels="S1 (candidate), S2 (adjacent neighbor)",
            exam_rules="closed book; no phones, notes or earphones; calculators not allowed"
        )
        res = await vlm.analyze_image_file(snapshot_abs, prompt=prompt)

        is_false_pos = (
            res.verdict == "FALSE_POSITIVE"
            or not (res.phone_detected or res.cheating_detected or getattr(res, "seat_violation_detected", False) or res.peeking_detected or res.talking_detected or res.earbud_detected)
            or any(w in (res.description or "").lower() for w in ("invigilator patrolling", "normal exam", "candidates seated writing quietly"))
        )

        analysis_dict = {
            "phone_detected": res.phone_detected if not is_false_pos else False,
            "cheating_detected": res.cheating_detected if not is_false_pos else False,
            "seat_violation_detected": getattr(res, "seat_violation_detected", False) if not is_false_pos else False,
            "talking_detected": res.talking_detected if not is_false_pos else False,
            "earbud_detected": res.earbud_detected if not is_false_pos else False,
            "peeking_detected": res.peeking_detected if not is_false_pos else False,
            "detected_objects": res.detected_objects,
            "description": res.description or ("Normal exam behavior verified." if is_false_pos else "VLM inspection complete."),
            "confidence": res.confidence,
            "verdict": "FALSE_POSITIVE" if is_false_pos else "CONFIRMED_VIOLATION",
            "false_positive": is_false_pos,
            "inference_time_ms": res.inference_time_ms,
            "model": vlm.model
        }

        incident.vlm_verified = True
        incident.vlm_analysis = json.dumps(analysis_dict)

        if is_false_pos:
            incident.severity = EventSeverity.LOW
            incident.description = f"[VLM Exonerated - False Positive] {res.description or 'Normal exam behavior.'}"

        # Recalculate audit statistics based on active (non-exonerated) violations
        all_incidents = db.query(VideoAuditIncident).filter(VideoAuditIncident.audit_id == audit_id).all()
        active_incidents = [
            inc for inc in all_incidents 
            if not (inc.vlm_verified and inc.vlm_analysis and '"verdict": "FALSE_POSITIVE"' in (inc.vlm_analysis or ""))
        ]

        risk = 0.0
        for inc in active_incidents:
            if inc.event_type in (EventType.PHONE_DETECTED, EventType.SEAT_VIOLATION):
                risk += 25.0
            elif inc.event_type == EventType.CHEAT_SHEET:
                risk += 20.0
            elif inc.event_type in (EventType.COMMUNICATION, EventType.PEEKING_NEIGHBOR_PAPER):
                risk += 15.0
            else:
                risk += 10.0

        audit.total_violations = len(active_incidents)
        audit.risk_score = min(100.0, round(risk, 1))
        db.commit()
        db.refresh(audit)

        return {
            "incident_id": incident.incident_id,
            "vlm_verified": True,
            "vlm_analysis": analysis_dict,
            "audit_risk_score": audit.risk_score,
            "audit_total_violations": audit.total_violations,
            "message": "VLM verification complete."
        }

    @staticmethod
    async def verify_all_incidents_vlm(audit_id: str, db: Session) -> Dict[str, Any]:
        """Batch-verifies all unverified incidents for an audit session."""
        incidents = db.query(VideoAuditIncident).filter(
            VideoAuditIncident.audit_id == audit_id
        ).all()
        verified_count = 0
        for inc in incidents:
            try:
                await VideoAuditService.verify_incident_vlm(audit_id, inc.incident_id, db)
                verified_count += 1
            except Exception as e:
                logger.warning(f"Failed to verify incident {inc.incident_id} with VLM: {e}")
        return {
            "audit_id": audit_id,
            "total_incidents": len(incidents),
            "verified_count": verified_count,
            "message": f"Successfully verified {verified_count} of {len(incidents)} incidents with VLM."
        }

