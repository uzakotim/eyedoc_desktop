import cv2
import math
import numpy as np
import sys
import threading
import time

class CameraService:
    def __init__(self, camera_index=0, target_fps=15, target_width=320, target_height=240):
        self.camera_index = camera_index
        self.cap = None
        self.is_running = True
        self.is_streaming = True
        self.mirror = True
        self.frame_lock = threading.Lock()
        self._frame_cond = threading.Condition(self.frame_lock)
        self._stop_event = threading.Event()
        self._latest_gray = None
        self._frame_seq = 0
        self._frame_is_live = False
        self.latest_jpeg = None
        self._jpeg_seq = -1
        self._preview_active = True
        self._last_jpeg_request_time = 0.0
        self._paused_fallback_jpeg = None
        self._last_disconnected_render = 0.0
        self.connected = False
        self.error_message = None
        self.fps = 0.0
        self.anim_step = 0
        self.resolution = (320, 240)
        self.target_fps = target_fps
        self.frame_interval = 1.0 / target_fps
        self.target_width = target_width
        self.target_height = target_height

        # Start background capture thread
        self.thread = threading.Thread(target=self._capture_loop, name="CameraCapture", daemon=True)
        self.thread.start()

    def _open_camera(self):
        """Attempts to open camera using platform-appropriate backend."""
        try:
            if sys.platform == 'darwin':
                # Try AVFoundation backend on macOS
                cap = cv2.VideoCapture(self.camera_index, cv2.CAP_AVFOUNDATION)
                if not cap.isOpened():
                    cap = cv2.VideoCapture(self.camera_index)
            elif sys.platform.startswith('win'):
                # Try DirectShow backend on Windows
                cap = cv2.VideoCapture(self.camera_index, cv2.CAP_DSHOW)
                if not cap.isOpened():
                    cap = cv2.VideoCapture(self.camera_index)
            else:
                cap = cv2.VideoCapture(self.camera_index)

            if cap.isOpened():
                # Request target FPS from the camera hardware/driver
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                cap.set(cv2.CAP_PROP_FPS, self.target_fps)
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.target_width)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.target_height)
                # Read a few warmup frames so auto-exposure engages properly
                for _ in range(2):
                    cap.read()

                w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or self.target_width)
                h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or self.target_height)
                self.resolution = (w, h)
                return cap
            else:
                return None
        except Exception as e:
            self.error_message = str(e)
            return None

    def _create_fallback_frame(self, message=None):
        """Generates an animated high-tech placeholder frame when camera is unavailable."""
        w, h = 640, 480
        img = np.zeros((h, w, 3), dtype=np.uint8)
        img[:] = (22, 20, 28)

        cx, cy = w // 2, h // 2 - 20
        self.anim_step = (self.anim_step + 1) % 360

        pulse = int(10 * math.sin(math.radians(self.anim_step * 2)))
        r1 = 70 + pulse
        r2 = 100 + pulse
        cv2.circle(img, (cx, cy), max(10, r1), (45, 38, 55), 2)
        cv2.circle(img, (cx, cy), max(20, r2), (35, 30, 45), 1)

        angle = math.radians(self.anim_step * 3)
        sx = int(cx + r1 * math.cos(angle))
        sy = int(cy + r1 * math.sin(angle))
        cv2.line(img, (cx, cy), (sx, sy), (180, 130, 255), 2)

        # Draw eye silhouette in center
        cv2.ellipse(img, (cx, cy), (32, 18), 0, 0, 360, (220, 210, 255), 2)
        cv2.circle(img, (cx, cy), 9, (190, 120, 255), -1)
        cv2.circle(img, (cx + 3, cy - 3), 3, (255, 255, 255), -1)

        title = f"EyeDoc Camera #{self.camera_index}"
        cv2.putText(img, title, (cx - 85, cy + 85), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2, cv2.LINE_AA)

        status_text = message or (self.error_message if self.error_message else "Connecting to camera...")
        cv2.putText(img, status_text, (cx - 130, cy + 115), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (160, 150, 180), 1, cv2.LINE_AA)

        ts = time.strftime("%H:%M:%S")
        cv2.putText(img, f"OpenCV • {ts}", (16, h - 16), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (100, 95, 115), 1, cv2.LINE_AA)

        _, buf = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        return buf.tobytes()

    def _capture_loop(self):
        last_time = time.monotonic()
        fps_count = 0
        retry_interval = 2.0
        last_retry = 0.0

        while self.is_running and not self._stop_event.is_set():
            now = time.monotonic()

            # If streaming is paused by user: cache one static fallback frame and sleep
            if not self.is_streaming:
                if self._paused_fallback_jpeg is None:
                    self._paused_fallback_jpeg = self._create_fallback_frame("Camera preview paused")
                with self._frame_cond:
                    self.latest_jpeg = self._paused_fallback_jpeg
                    self._jpeg_seq = -1
                    self._frame_is_live = False
                    self._frame_cond.notify_all()
                self._stop_event.wait(0.5)
                continue

            # Handle camera opening / reconnection
            if not self.connected or self.cap is None:
                if now - last_retry >= retry_interval:
                    last_retry = now
                    self.cap = self._open_camera()
                    if self.cap is not None:
                        self.connected = True
                        self.error_message = None
                        self._paused_fallback_jpeg = None
                        last_time = time.monotonic()
                        fps_count = 0
                    else:
                        self.connected = False
                        if not self.error_message:
                            self.error_message = f"Camera #{self.camera_index} not authorized / busy"

            if self.connected and self.cap is not None:
                loop_start_time = time.monotonic()

                ret, frame = self.cap.read()
                if ret and frame is not None:
                    # Convert to grayscale first (1 channel makes resize/flip ~3x cheaper)
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    # Downscale to max target_width x target_height while preserving aspect ratio
                    h, w = gray.shape[:2]
                    if w > self.target_width:
                        new_h = max(1, int(h * (self.target_width / w)))
                        gray = cv2.resize(gray, (self.target_width, new_h), interpolation=cv2.INTER_AREA)
                    elif h > self.target_height:
                        new_w = max(1, int(w * (self.target_height / h)))
                        gray = cv2.resize(gray, (new_w, self.target_height), interpolation=cv2.INTER_AREA)

                    # Apply mirror mode if enabled (standard for front webcams)
                    if self.mirror:
                        gray = cv2.flip(gray, 1)

                    # Only encode JPEG eagerly when preview is visible or a client recently pulled JPEG
                    need_jpeg = self._preview_active or (
                        (loop_start_time - self._last_jpeg_request_time) < 2.0
                    )
                    jpeg_bytes = None
                    if need_jpeg:
                        ret_enc, buf = cv2.imencode('.jpg', gray, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                        if ret_enc:
                            jpeg_bytes = buf.tobytes()

                    with self._frame_cond:
                        self._latest_gray = gray
                        self._frame_seq += 1
                        self._frame_is_live = True
                        if jpeg_bytes is not None:
                            self.latest_jpeg = jpeg_bytes
                            self._jpeg_seq = self._frame_seq
                        self._frame_cond.notify_all()

                    # Calculate FPS
                    fps_count += 1
                    elapsed_fps = time.monotonic() - last_time
                    if elapsed_fps >= 1.0:
                        self.fps = round(fps_count / elapsed_fps, 1)
                        fps_count = 0
                        last_time = time.monotonic()

                    # Enforce target FPS sleep (interruptible on stop)
                    elapsed = time.monotonic() - loop_start_time
                    sleep_time = self.frame_interval - elapsed
                    if sleep_time > 0:
                        self._stop_event.wait(sleep_time)
                    continue
                else:
                    # Frame read failure
                    self.connected = False
                    if self.cap:
                        try:
                            self.cap.release()
                        except Exception:
                            pass
                        self.cap = None

            # Fallback frame when disconnected: refresh at most 1 FPS (was 20 FPS)
            if (now - self._last_disconnected_render) >= 1.0 or self.latest_jpeg is None:
                self._last_disconnected_render = now
                jpeg = self._create_fallback_frame()
                with self._frame_cond:
                    self.latest_jpeg = jpeg
                    self._jpeg_seq = -1
                    self._frame_is_live = False
                    self._frame_cond.notify_all()
            self._stop_event.wait(0.5)

    def set_preview_active(self, active: bool):
        """Enable/disable eager JPEG encoding for the preview window."""
        self._preview_active = bool(active)

    def get_latest_frame(self, last_seq=None, timeout=0.5):
        """Return (seq, gray_frame, is_live). Waits efficiently for a new frame if last_seq matches."""
        with self._frame_cond:
            if last_seq is not None and self._frame_seq == last_seq and self.is_running:
                self._frame_cond.wait(timeout=timeout)
            return self._frame_seq, self._latest_gray, self._frame_is_live

    def get_jpeg_with_seq(self):
        """Return (seq, jpeg_bytes), encoding lazily on demand if needed."""
        self._last_jpeg_request_time = time.monotonic()
        gray_to_encode = None
        seq = -1
        with self._frame_cond:
            if self._frame_is_live and self._latest_gray is not None:
                seq = self._frame_seq
                if self.latest_jpeg is not None and self._jpeg_seq == seq:
                    return seq, self.latest_jpeg
                gray_to_encode = self._latest_gray
            elif self.latest_jpeg is not None:
                return self._jpeg_seq, self.latest_jpeg

        if gray_to_encode is not None:
            ret_enc, buf = cv2.imencode('.jpg', gray_to_encode, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
            if ret_enc:
                jpeg_bytes = buf.tobytes()
                with self._frame_cond:
                    if self._frame_seq == seq:
                        self.latest_jpeg = jpeg_bytes
                        self._jpeg_seq = seq
                return seq, jpeg_bytes

        fallback = self._create_fallback_frame()
        return -1, fallback

    def get_jpeg(self):
        _, jpeg = self.get_jpeg_with_seq()
        return jpeg

    def generate_mjpeg(self):
        """Generator yielding MJPEG multipart frames only when new frames arrive."""
        last_seq = -2
        while self.is_running and not self._stop_event.is_set():
            self._last_jpeg_request_time = time.monotonic()
            with self._frame_cond:
                if self._frame_seq == last_seq and self._frame_is_live and self.is_running:
                    self._frame_cond.wait(timeout=0.5)
            seq, jpeg = self.get_jpeg_with_seq()
            if seq == last_seq and seq >= 0:
                self._stop_event.wait(0.05)
                continue
            last_seq = seq
            yield (
                b'--frame\r\n'
                b'Content-Type: image/jpeg\r\n'
                b'Content-Length: ' + str(len(jpeg)).encode('ascii') + b'\r\n\r\n'
                + jpeg + b'\r\n'
            )
            if not self._frame_is_live:
                self._stop_event.wait(0.5)

    def toggle_mirror(self):
        self.mirror = not self.mirror
        return self.mirror

    def toggle_streaming(self):
        self.is_streaming = not self.is_streaming
        with self._frame_cond:
            if not self.is_streaming:
                self._frame_is_live = False
            self._frame_cond.notify_all()
        return self.is_streaming

    def switch_camera(self):
        """Switches between camera index 0 and 1."""
        with self.frame_lock:
            if self.cap:
                try:
                    self.cap.release()
                except Exception:
                    pass
                self.cap = None
            self.camera_index = 1 if self.camera_index == 0 else 0
            self.connected = False
            self.error_message = f"Switching to camera #{self.camera_index}..."
        return self.camera_index

    def retry_connection(self):
        if self.cap:
            try:
                self.cap.release()
            except Exception:
                pass
            self.cap = None
        self.connected = False
        self.error_message = None

    def get_status(self):
        return {
            "connected": self.connected,
            "streaming": self.is_streaming,
            "mirror": self.mirror,
            "camera_index": self.camera_index,
            "fps": self.fps,
            "resolution": list(self.resolution),
            "error": self.error_message
        }

    def stop(self):
        self.is_running = False
        self._stop_event.set()
        with self._frame_cond:
            self._frame_cond.notify_all()
        if self.cap:
            try:
                self.cap.release()
            except Exception:
                pass
            self.cap = None
