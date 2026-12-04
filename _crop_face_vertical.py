import os
import cv2
import numpy as np
import time
import subprocess

# -------------------------------------------------------------------
# Hard-coded configuration variables - update these with your paths!
# -------------------------------------------------------------------

INPUT_FOLDER = "path_to_your_folder"  
OUTPUT_FOLDER = "path_to_your_output_folder"  
OVERLAY_PATH = "path_to_your_overlay.png"  
here = os.path.dirname(os.path.abspath(__file__))
CAFFE_MODEL = os.path.join(here, "utils", "res10_300x300_ssd_iter_140000.caffemodel")
PROTOTXT = os.path.join(here, "utils", "deploy.prototxt.txt")
YUNET_MODEL = os.getenv("YUNET_MODEL", os.path.join(here, "utils", "face_detection_yunet_2023mar.onnx"))
# -------------------------------------------------------------------

def get_video_files(input_folder):
    supported_ext = [".mp4", ".mov", ".avi", ".mkv"]
    return [os.path.join(input_folder, f) for f in os.listdir(input_folder)
            if os.path.splitext(f)[1].lower() in supported_ext]

def load_overlay(overlay_path, output_size):
    overlay = cv2.imread(overlay_path, cv2.IMREAD_UNCHANGED)
    if overlay is None:
        return None
    return cv2.resize(overlay, output_size)

def _detect_raw_faces(frame, net, conf_threshold=0.7, yunet_detector=None):
    """Return list of ``(x1, y1, x2, y2)`` face boxes using YuNet or Caffe SSD."""
    h, w = frame.shape[:2]
    boxes = []
    if yunet_detector is not None:
        yunet_detector.setInputSize((w, h))
        _, faces = yunet_detector.detect(frame)
        if faces is not None:
            for row in faces:
                score = float(row[-1])
                if score > conf_threshold:
                    x1 = max(0, int(row[0]))
                    y1 = max(0, int(row[1]))
                    x2 = min(w - 1, int(row[0] + row[2]))
                    y2 = min(h - 1, int(row[1] + row[3]))
                    if x2 > x1 and y2 > y1:
                        boxes.append((x1, y1, x2, y2))
        return boxes

    blob = cv2.dnn.blobFromImage(frame, 1.0, (300, 300), (104.0, 177.0, 123.0))
    net.setInput(blob)
    detections = net.forward()
    for i in range(detections.shape[2]):
        confidence = detections[0, 0, i, 2]
        if confidence > conf_threshold:
            box = detections[0, 0, i, 3:7] * np.array([w, h, w, h])
            (x1, y1, x2, y2) = box.astype("int")
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w - 1, x2), min(h - 1, y2)
            if x2 > x1 and y2 > y1:
                boxes.append((x1, y1, x2, y2))
    return boxes


def detect_face_center(frame, prev_gray, last_center, last_area, net, conf_threshold=0.7, yunet_detector=None, return_pair=False):
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

    valid_faces = []
    for (x1, y1, x2, y2) in _detect_raw_faces(frame, net, conf_threshold=conf_threshold, yunet_detector=yunet_detector):
        area = (x2 - x1) * (y2 - y1)
        if area < 1000:
            continue
        center = ((x1 + x2) // 2, (y1 + y2) // 2)
        motion_score = 0.0
        if prev_gray is not None:
            roi_current = gray[y1:y2, x1:x2]
            roi_prev = prev_gray[y1:y2, x1:x2]
            if roi_current.shape == roi_prev.shape and roi_current.size > 0:
                diff = cv2.absdiff(roi_current, roi_prev)
                motion_score = float(np.mean(diff))
        else:
            motion_score = 2.0
        valid_faces.append({'center': center, 'area': area, 'motion_score': motion_score})

    if not valid_faces:
        return (None, None, gray, None) if return_pair else (None, None, gray)

    max_area_in_frame = max(f['area'] for f in valid_faces)
    pair_centers = None
    if len(valid_faces) >= 2:
        big = sorted([f for f in valid_faces if f['area'] >= max_area_in_frame * 0.35],
                     key=lambda f: f['center'][0])
        if len(big) >= 2 and abs(big[-1]['center'][0] - big[0]['center'][0]) >= w * 0.20:
            pair_centers = (big[0]['center'], big[-1]['center'])

    if last_area is not None:
        valid_faces = [f for f in valid_faces if f['area'] > last_area * 0.3]

    if not valid_faces:
        return (None, None, gray, pair_centers) if return_pair else (None, None, gray)

    max_area_in_frame = max(f['area'] for f in valid_faces)
    candidates = [f for f in valid_faces if f['area'] >= max_area_in_frame * 0.4]

    if last_center is not None:
        closest = min(candidates, key=lambda f: np.sqrt((f['center'][0] - last_center[0])**2 + (f['center'][1] - last_center[1])**2))
        dist = np.sqrt((closest['center'][0] - last_center[0])**2 + (closest['center'][1] - last_center[1])**2)

        if dist < w * 0.20 or closest['motion_score'] > 1.0:
            res = (closest['center'], closest['area'], gray)
            return (*res, pair_centers) if return_pair else res
        return (None, None, gray, pair_centers) if return_pair else (None, None, gray)

    best_candidate = max(candidates, key=lambda f: f['area'] * (1.0 + f['motion_score']))
    res = (best_candidate['center'], best_candidate['area'], gray)
    return (*res, pair_centers) if return_pair else res


def render_split_screen_frame(frame, left_center, right_center, orig_width, orig_height):
    """Render a 1080x1920 vertical split-screen frame (top=left speaker, bottom=right speaker)."""
    half_aspect = 1080 / 960  # 9:8 per half
    if int(half_aspect * orig_height) <= orig_width:
        half_h = orig_height
        half_w = int(half_aspect * orig_height)
    else:
        half_w = orig_width
        half_h = max(2, int(orig_width / half_aspect))

    halves = []
    for cx, cy in (left_center, right_center):
        x0 = max(0, min(int(cx) - half_w // 2, orig_width - half_w))
        y0 = max(0, min(int(cy) - half_h // 2, orig_height - half_h))
        crop = frame[y0:y0 + half_h, x0:x0 + half_w]
        halves.append(cv2.resize(crop, (1080, 960)))
    return np.vstack(halves)


def smooth_centers_by_scene(stable_centers, scene_cuts, window_size):
    """Apply moving-average smoothing independently within each scene segment."""
    if not stable_centers:
        return []
    n = len(stable_centers)
    boundaries = sorted({0, n, *(c for c in scene_cuts if 0 < c < n)})
    smoothed = []
    for start, end in zip(boundaries[:-1], boundaries[1:]):
        seg = stable_centers[start:end]
        if len(seg) > window_size and window_size > 1:
            xs = [c[0] for c in seg]
            ys = [c[1] for c in seg]
            pad_size = window_size // 2
            xs_padded = np.pad(xs, (pad_size, window_size - pad_size - 1), mode='edge')
            ys_padded = np.pad(ys, (pad_size, window_size - pad_size - 1), mode='edge')
            kernel = np.ones(window_size) / window_size
            xs_sm = np.convolve(xs_padded, kernel, mode='valid')
            ys_sm = np.convolve(ys_padded, kernel, mode='valid')
            smoothed.extend(zip(map(int, xs_sm), map(int, ys_sm)))
        else:
            smoothed.extend(seg)
    return smoothed


def process_video(video_path, output_path, net, overlay, window_size=30, detect_every=2, scene_threshold=35.0, yunet_detector=None, split_screen=False):
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        print(f"[Error] Could not open video: {video_path}")
        return

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    orig_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    orig_height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))

    desired_aspect = 9 / 16
    if int(desired_aspect * orig_height) <= orig_width:
        crop_w = int(desired_aspect * orig_height)
        crop_h = orig_height
    else:
        crop_w = orig_width
        crop_h = int(orig_width / desired_aspect)

    detect_scale = min(1.0, 640.0 / max(1, orig_width))
    detect_every = max(1, int(detect_every))

    print(f"Pass 1 (face detection, every {detect_every} frame(s), scale={detect_scale:.2f}) for video: {video_path}")
    face_centers = []
    pair_frames = []
    scene_cuts = []
    start_time = time.time()

    prev_gray = None
    last_known_center = None
    last_known_area = None
    frames_lost = 0

    frame_idx = 0
    while True:
        ret, frame = cap.read()
        if not ret:
            break

        if detect_scale < 1.0:
            small_frame = cv2.resize(frame, (int(orig_width * detect_scale), int(orig_height * detect_scale)))
        else:
            small_frame = frame
        small_gray = cv2.cvtColor(small_frame, cv2.COLOR_BGR2GRAY)

        is_scene_cut = False
        if prev_gray is not None and prev_gray.shape == small_gray.shape:
            scene_diff = float(np.mean(cv2.absdiff(small_gray, prev_gray)))
            if scene_diff > scene_threshold:
                is_scene_cut = True
                scene_cuts.append(frame_idx)
                last_known_center = None
                last_known_area = None
                frames_lost = 0

        if is_scene_cut or (frame_idx % detect_every == 0):
            scaled_last_center = (
                (int(last_known_center[0] * detect_scale), int(last_known_center[1] * detect_scale))
                if last_known_center is not None else None
            )
            scaled_last_area = (
                last_known_area * (detect_scale ** 2)
                if last_known_area is not None else None
            )
            center_s, area_s, prev_gray, pair_s = detect_face_center(
                small_frame, prev_gray, scaled_last_center, scaled_last_area, net,
                conf_threshold=0.7, yunet_detector=yunet_detector, return_pair=True,
            )
            if pair_s is not None:
                pair_frames.append((
                    (int(pair_s[0][0] / detect_scale), int(pair_s[0][1] / detect_scale)),
                    (int(pair_s[1][0] / detect_scale), int(pair_s[1][1] / detect_scale)),
                ))
            else:
                pair_frames.append(None)
            if center_s is not None:
                center = (int(center_s[0] / detect_scale), int(center_s[1] / detect_scale))
                area = area_s / (detect_scale ** 2)
                last_known_center = center
                last_known_area = area
                frames_lost = 0
            else:
                center = None
                frames_lost += 1
                if frames_lost > 5:
                    last_known_center = None
                    last_known_area = None
            face_centers.append(center)
        else:
            prev_gray = small_gray
            face_centers.append(None)
            pair_frames.append(pair_frames[-1] if pair_frames else None)

        frame_idx += 1
        if frame_idx % 30 == 0 or frame_idx == total_frames:
            elapsed = time.time() - start_time
            if frame_idx > 0:
                estimated = (elapsed / frame_idx) * (total_frames - frame_idx)
                print(f"  Detected {frame_idx}/{total_frames} frames. Estimated time remaining: {estimated:.2f} sec.")
    cap.release()

    # --- UMPLEREA GOLURILOR (Forward/Backward Fill) ---
    last_center = None
    for i in range(len(face_centers)):
        if face_centers[i] is None and last_center is not None:
            face_centers[i] = last_center
        elif face_centers[i] is not None:
            last_center = face_centers[i]

    last_center = None
    for i in range(len(face_centers) - 1, -1, -1):
        if face_centers[i] is None and last_center is not None:
            face_centers[i] = last_center
        elif face_centers[i] is not None:
            last_center = face_centers[i]

    # --- ETAPA 1: FILTRUL DEADZONE ---
    # Înlătură micro-mișcările și tremurul
    deadzone_threshold = 15
    stable_centers = []
    prev_center = None
    for center in face_centers:
        if center is None:
            center = (orig_width // 2, orig_height // 2)
        if prev_center is None:
            stable = center
        else:
            dist = np.sqrt((center[0] - prev_center[0])**2 + (center[1] - prev_center[1])**2)
            if dist < deadzone_threshold:
                stable = prev_center 
            else:
                stable = center
        stable_centers.append(stable)
        prev_center = stable

    # --- ETAPA 2: FILTRUL CINEMATIC (MOVING AVERAGE PE SCENĂ) ---
    smoothed_centers = smooth_centers_by_scene(stable_centers, scene_cuts, window_size)

    # Pass 2: Rendering directly through ffmpeg pipe (single-pass H.264 + audio)
    cap = cv2.VideoCapture(video_path)
    safe_fps = fps if (fps and np.isfinite(fps) and fps > 0) else 30.0
    final_output = output_path + ".mp4"

    encode_args = [
        "-c:v", "libx264", "-crf", "18", "-preset", "fast",
        "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
    ]
    try:
        from gpu import GPU_ENCODER_QUALITY, select_auto_gpu_encoder
        gpu_enc = select_auto_gpu_encoder()
        if gpu_enc and gpu_enc in GPU_ENCODER_QUALITY:
            encode_args = list(GPU_ENCODER_QUALITY[gpu_enc])
    except Exception:
        pass

    cmd = [
        "ffmpeg", "-nostdin", "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24", "-s", "1080x1920", "-r", f"{safe_fps:.6f}",
        "-i", "pipe:0",
        "-i", video_path,
        "-map", "0:v:0", "-map", "1:a?",
        *encode_args,
        "-c:a", "aac", "-b:a", "192k", "-shortest",
        final_output,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    print(f"Pass 2 (video processing via ffmpeg pipe) for video: {video_path}")
    start_time = time.time()
    frame_idx = 0

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break

            pair = pair_frames[frame_idx] if (split_screen and frame_idx < len(pair_frames)) else None
            if pair is not None:
                resized_frame = render_split_screen_frame(frame, pair[0], pair[1], orig_width, orig_height)
            else:
                center = smoothed_centers[frame_idx] if frame_idx < len(smoothed_centers) else (orig_width // 2, orig_height // 2)
                cx, cy = center

                crop_x = cx - crop_w // 2
                crop_y = cy - crop_h // 2
                crop_x = max(0, min(crop_x, orig_width - crop_w))
                crop_y = max(0, min(crop_y, orig_height - crop_h))

                crop_frame = frame[crop_y:crop_y + crop_h, crop_x:crop_x + crop_w]
                resized_frame = cv2.resize(crop_frame, (1080, 1920))

            if overlay is not None:
                if overlay.shape[2] == 4:
                    overlay_bgr = overlay[:, :, :3]
                    overlay_alpha = overlay[:, :, 3] / 255.0
                    alpha_3 = cv2.merge([overlay_alpha, overlay_alpha, overlay_alpha])
                    resized_frame = (overlay_bgr * alpha_3 + resized_frame * (1 - alpha_3)).astype(np.uint8)
                else:
                    resized_frame = cv2.addWeighted(overlay, 0.5, resized_frame, 0.5, 0)

            proc.stdin.write(resized_frame.tobytes())
            frame_idx += 1

            if frame_idx % 30 == 0 or frame_idx == total_frames:
                elapsed = time.time() - start_time
                estimated = (elapsed / frame_idx) * (total_frames - frame_idx)
                print(f"  Processed {frame_idx}/{total_frames} frames. Estimated time remaining: {estimated:.2f} sec.")
    finally:
        cap.release()
        if proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except Exception:
                pass

    stderr_bytes = proc.stderr.read() if proc.stderr else b""
    rc = proc.wait()
    if rc != 0:
        err_tail = stderr_bytes.decode("utf-8", errors="replace")[-800:]
        raise RuntimeError(f"ffmpeg crop pipe failed (rc={rc}): {err_tail}")
    print(f"Finished processing video: {final_output}")

def main(input_path=None, output_dir=None, overlay_path=None,
         proto=PROTOTXT, model=CAFFE_MODEL, window_size=30, cpu_only=False,
         detect_every=2, detector="auto", split_screen=False):
    if output_dir is None:
        output_dir = OUTPUT_FOLDER
    if not os.path.exists(output_dir):
        os.makedirs(output_dir)

    overlay = None
    if overlay_path is not None:
        overlay = load_overlay(overlay_path, (1080, 1920))

    yunet_detector = None
    if detector in ("auto", "yunet") and hasattr(cv2, "FaceDetectorYN_create") and os.path.isfile(YUNET_MODEL):
        try:
            yunet_detector = cv2.FaceDetectorYN_create(YUNET_MODEL, "", (320, 320), 0.7, 0.3, 5000)
            print(f"Using YuNet face detector: {YUNET_MODEL}")
        except Exception as exc:
            print(f"YuNet init failed, falling back to Caffe SSD: {exc}")
            yunet_detector = None

    net = cv2.dnn.readNetFromCaffe(proto, model)
    
    if not cpu_only:
        try:
            net.setPreferableBackend(cv2.dnn.DNN_BACKEND_CUDA)
            net.setPreferableTarget(cv2.dnn.DNN_TARGET_CUDA)
            print("Using CUDA for face detection.")
        except Exception as e:
            print("CUDA not available, using CPU. Error:", e)
    else:
        print("CPU-only mode requested. Bypassing CUDA.")

    if input_path is None:
        video_files = get_video_files(INPUT_FOLDER)
    elif os.path.isdir(input_path):
        video_files = get_video_files(input_path)
    else:
        video_files = [input_path]

    if not video_files:
        print("No supported video files found in:", input_path or INPUT_FOLDER)
        return

    use_split = split_screen or os.getenv("FACE_CROP_SPLIT_SCREEN", "0") == "1"
    for video_path in video_files:
        base_name = os.path.splitext(os.path.basename(video_path))[0]
        dest = os.path.join(output_dir, base_name + "_processed")
        print(f"\nProcessing video: {video_path}")
        process_video(video_path, dest, net, overlay, window_size=window_size,
                      detect_every=detect_every, yunet_detector=yunet_detector, split_screen=use_split)

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Crop face to vertical format")
    parser.add_argument("--input", help="input file or folder", required=True)
    parser.add_argument("--output", help="output folder", required=True)
    parser.add_argument("--overlay", help="optional overlay PNG path")
    parser.add_argument("--proto", default=PROTOTXT, help="Caffe prototxt")
    parser.add_argument("--model", default=CAFFE_MODEL, help="Caffe model file")
    parser.add_argument("--window_size", type=int, default=30, help="Higher = smoother camera pans (e.g. 15 to 60)")
    parser.add_argument("--detect-every", type=int, default=2, help="Run face detector every N frames (default 2)")
    parser.add_argument("--detector", default="auto", choices=["auto", "yunet", "caffe"], help="Face detector backend")
    parser.add_argument("--split-screen", action="store_true", help="Enable vertical split-screen when 2 speakers are present")
    parser.add_argument("--cpu-only", action="store_true", help="Force CPU-only processing")
    args = parser.parse_args()

    main(input_path=args.input,
         output_dir=args.output,
         overlay_path=args.overlay,
         proto=args.proto,
         model=args.model,
         window_size=args.window_size,
         cpu_only=args.cpu_only,
         detect_every=args.detect_every,
         detector=args.detector,
         split_screen=args.split_screen)