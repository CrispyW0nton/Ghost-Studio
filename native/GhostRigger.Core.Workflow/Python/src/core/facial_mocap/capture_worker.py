"""Offline MediaPipe face extraction for one recorded Facial MOCAP take.

Runs in whichever Python has ``mediapipe`` and ``opencv`` installed (it does not
import GhostStudio).  Reads the take video frame by frame, runs the MediaPipe
Face Landmarker in VIDEO mode and writes the ARKit-style blendshape scores, head
matrix and timestamps of every frame to a JSON file.  Times are given both from
the start of the video and from the start of the voice line (``--vo-start-ms``).

    python capture_worker.py --video take.mp4 --model face_landmarker.task \
        --out capture.json --vo-start-ms 3120

Prints ``PROGRESS\\t<done>\\t<total>`` lines and ends with ``DONE\\t<summary json>``.
Scores are inferred expression values, not geometry: they still need a neutral
calibration and artist review before they drive a final performance.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
import sys
from pathlib import Path

SCHEMA = "ghoststudio.facial-capture.v1"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def extract(video: Path, model: Path, out: Path, vo_start_ms: float = 0.0) -> dict:
    import cv2
    import mediapipe as mp

    vision = mp.tasks.vision
    options = vision.FaceLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(model)),
        running_mode=vision.RunningMode.VIDEO,
        num_faces=1,
        min_face_detection_confidence=0.5,
        min_face_presence_confidence=0.5,
        min_tracking_confidence=0.5,
        output_face_blendshapes=True,
        output_facial_transformation_matrixes=True,
    )
    capture = cv2.VideoCapture(str(video))
    if not capture.isOpened():
        raise RuntimeError(f"Cannot open video {video}")
    fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
    total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    names: list[str] = []
    frames: list[dict] = []
    last_ms = -1
    with vision.FaceLandmarker.create_from_options(options) as tracker:
        index = 0
        while True:
            ok, bgr = capture.read()
            if not ok:
                break
            position = capture.get(cv2.CAP_PROP_POS_MSEC)
            if not position and fps > 0:
                position = index * 1000.0 / fps
            # MediaPipe VIDEO mode needs strictly increasing integer timestamps.
            stamp = max(int(round(position)), last_ms + 1)
            last_ms = stamp
            image = mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
            result = tracker.detect_for_video(image, stamp)
            record = {
                "frame": index,
                "videoTime": round(stamp / 1000.0, 4),
                "time": round((stamp - vo_start_ms) / 1000.0, 4),
                "weights": None,
                "matrix": None,
                "faceHeightPx": 0,
            }
            if result.face_blendshapes:
                categories = [c for c in result.face_blendshapes[0] if c.category_name != "_neutral"]
                if not names:
                    names = [c.category_name for c in categories]
                record["weights"] = [round(float(c.score), 5) for c in categories]
                if result.facial_transformation_matrixes:
                    record["matrix"] = [round(float(v), 6) for v in result.facial_transformation_matrixes[0].flatten()]
                if result.face_landmarks:
                    ys = [p.y for p in result.face_landmarks[0]]
                    record["faceHeightPx"] = int((max(ys) - min(ys)) * bgr.shape[0])
            frames.append(record)
            index += 1
            if index % 15 == 0:
                print(f"PROGRESS\t{index}\t{max(total, index)}", flush=True)
    capture.release()
    valid = [f for f in frames if f["weights"] is not None]
    summary = {
        "frames": len(frames),
        "validFrames": len(valid),
        "coverage": round(len(valid) / len(frames), 4) if frames else 0.0,
        "minimumFaceHeightPx": min((f["faceHeightPx"] for f in valid), default=0),
        "fps": round(fps, 3),
    }
    payload = {
        "schema": SCHEMA,
        "source": str(video),
        "engine": f"MediaPipe Face Landmarker {getattr(mp, '__version__', '?')}",
        "model": {"path": str(model), "sha256": _sha256(model)},
        "voStartMs": vo_start_ms,
        "blendShapeNames": names,
        **summary,
        "scope": "Inferred expression scores and head pose. Needs neutral calibration and artist review; "
                 "no geometry or root translation is transferred.",
        "samples": frames,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload), encoding="utf-8")
    return summary


LIVE_MAGIC = b"GSF1"
LIVE_HEADER = struct.Struct("<4sIIq")  # magic, width, height, timestamp ms


def _read_exact(stream, count: int) -> bytes:
    chunks = []
    while count > 0:
        chunk = stream.read(count)
        if not chunk:
            return b""
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def live(model: Path) -> int:
    """Track frames streamed on stdin; answer one JSON line per frame on stdout.

    Input frames: ``LIVE_HEADER`` followed by width*height*3 RGB bytes.  The
    GUI sends a new frame only after it has the answer to the previous one, so
    there is never a backlog and latency stays at one inference.
    """

    import mediapipe as mp
    import numpy as np

    vision = mp.tasks.vision
    options = vision.FaceLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(model)),
        running_mode=vision.RunningMode.VIDEO,
        num_faces=1,
        min_face_detection_confidence=0.5,
        min_face_presence_confidence=0.5,
        min_tracking_confidence=0.5,
        output_face_blendshapes=True,
        output_facial_transformation_matrixes=True,
    )
    stdin = sys.stdin.buffer
    out = sys.stdout
    last = -1
    names_sent = False
    with vision.FaceLandmarker.create_from_options(options) as tracker:
        out.write("READY\n")
        out.flush()
        while True:
            header = _read_exact(stdin, LIVE_HEADER.size)
            if not header:
                return 0
            magic, width, height, stamp = LIVE_HEADER.unpack(header)
            if magic != LIVE_MAGIC:
                raise RuntimeError("live stream lost frame sync")
            data = _read_exact(stdin, width * height * 3)
            if not data:
                return 0
            stamp = max(int(stamp), last + 1)
            last = stamp
            pixels = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
            result = tracker.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=pixels), stamp)
            record: dict = {"t": stamp, "w": None, "m": None}
            if result.face_blendshapes:
                categories = [c for c in result.face_blendshapes[0] if c.category_name != "_neutral"]
                if not names_sent:
                    record["names"] = [c.category_name for c in categories]
                    names_sent = True
                record["w"] = [round(float(c.score), 4) for c in categories]
                if result.facial_transformation_matrixes:
                    record["m"] = [round(float(v), 5) for v in result.facial_transformation_matrixes[0].flatten()]
            out.write(json.dumps(record) + "\n")
            out.flush()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="MediaPipe face extraction for a Facial MOCAP take")
    parser.add_argument("--video")
    parser.add_argument("--model")
    parser.add_argument("--out")
    parser.add_argument("--vo-start-ms", type=float, default=0.0)
    parser.add_argument("--probe", action="store_true", help="only check that mediapipe and cv2 import")
    parser.add_argument("--live", action="store_true", help="track frames streamed on stdin")
    args = parser.parse_args(argv)
    if args.probe:
        import cv2  # noqa: F401
        import mediapipe  # noqa: F401

        print("OK\t" + sys.executable, flush=True)
        return 0
    if args.live:
        if not args.model:
            parser.error("--model is required")
        return live(Path(args.model))
    if not (args.video and args.model and args.out):
        parser.error("--video, --model and --out are required")
    summary = extract(Path(args.video), Path(args.model), Path(args.out), args.vo_start_ms)
    print("DONE\t" + json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as error:  # surfaced to the GUI through stderr
        print(f"ERROR\t{type(error).__name__}: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
