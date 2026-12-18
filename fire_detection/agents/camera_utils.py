# agents/camera_utils.py

import gc
import logging
import os
import threading
import time
from pathlib import Path
import cv2
import numpy as np
from django.conf import settings

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

# Configuration du logger
logger = logging.getLogger(__name__)

IS_RENDER = bool(os.environ.get("RENDER"))

# Mặc định luôn dùng mô hình YOLO (fire_smoke_best.pt) trên cả local và Render.
# Có thể chuyển sang 'opencv' bằng biến môi trường DETECTOR_MODE=opencv nếu cần.
DETECTOR_MODE = os.environ.get("DETECTOR_MODE", "yolo").strip().lower()
logger.info(f"Chế độ phát hiện lửa/khói đang dùng: {DETECTOR_MODE} (Render={IS_RENDER})")

# Configuration du chemin de base du projet
BASE_DIR = Path(__file__).resolve().parent.parent

# Recherche du modèle YOLO dans plusieurs emplacements possibles
MODEL_PATHS = [
    BASE_DIR / 'fire_smoke_best.pt',
    BASE_DIR / 'FireShield.pt',
    BASE_DIR / 'Hakim-F.pt',
    BASE_DIR / 'yolov8n.pt',
]

model = None
_torch_module = None
_model_loaded = False
_model_lock = threading.Lock()
_predict_lock = threading.Lock()


def _detect_fire_smoke_opencv(frame_bgr, fire_conf=0.45, smoke_conf=0.35):
    """
    Bộ phát hiện lửa/khói siêu nhẹ bằng OpenCV (không nạp PyTorch/YOLO),
    giữ mức RAM ~120MB để stream video mượt trên gói Render Free 512MB.
    """
    annotated = frame_bgr.copy()
    h, w = annotated.shape[:2]
    frame_area = float(max(1, h * w))

    blurred = cv2.GaussianBlur(annotated, (7, 7), 0)
    hsv = cv2.cvtColor(blurred, cv2.COLOR_BGR2HSV)

    # 1. Nhận diện vùng lửa (màu đỏ/cam/vàng sáng có độ bão hòa cao)
    fire_mask1 = cv2.inRange(hsv, np.array([0, 120, 180]), np.array([35, 255, 255]))
    fire_mask2 = cv2.inRange(hsv, np.array([165, 120, 180]), np.array([180, 255, 255]))
    fire_mask = cv2.bitwise_or(fire_mask1, fire_mask2)

    kernel = np.ones((5, 5), np.uint8)
    fire_mask = cv2.morphologyEx(fire_mask, cv2.MORPH_OPEN, kernel)
    fire_mask = cv2.dilate(fire_mask, kernel, iterations=2)

    has_fire = False
    max_fire_conf = 0.0
    min_fire_area = max(250.0, frame_area * 0.0015)

    contours, _ = cv2.findContours(fire_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in sorted(contours, key=cv2.contourArea, reverse=True)[:5]:
        area = cv2.contourArea(cnt)
        if area < min_fire_area:
            continue
        x, y, bw, bh = cv2.boundingRect(cnt)
        roi_v = hsv[y:y + bh, x:x + bw, 2]
        brightness_score = float(np.mean(roi_v)) / 255.0 if roi_v.size else 0.7
        area_bonus = min(0.25, (area / frame_area) * 4.0)
        conf = round(min(0.97, 0.45 + 0.35 * brightness_score + area_bonus), 2)
        if conf >= fire_conf:
            has_fire = True
            max_fire_conf = max(max_fire_conf, conf)
            cv2.rectangle(annotated, (x, y), (x + bw, y + bh), (0, 0, 255), 2)
            cv2.putText(
                annotated,
                f"Fire {conf:.2f}",
                (x, max(20, y - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (0, 0, 255),
                2,
                cv2.LINE_AA,
            )

    # 2. Nhận diện vùng khói (khói xám đậm/trắng sáng và khói ngả nâu/cam gần lửa, loại trừ vùng lửa)
    smoke_gray = cv2.inRange(hsv, np.array([0, 0, 60]), np.array([180, 75, 245]))
    smoke_warm = cv2.inRange(hsv, np.array([5, 40, 70]), np.array([38, 120, 235]))
    smoke_mask = cv2.bitwise_or(smoke_gray, smoke_warm)
    smoke_mask = cv2.bitwise_and(smoke_mask, cv2.bitwise_not(fire_mask))
    smoke_mask = cv2.morphologyEx(smoke_mask, cv2.MORPH_OPEN, kernel)
    smoke_mask = cv2.dilate(smoke_mask, kernel, iterations=2)

    has_smoke = False
    max_smoke_conf = 0.0
    min_smoke_area = max(900.0, frame_area * 0.008)

    s_contours, _ = cv2.findContours(smoke_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in sorted(s_contours, key=cv2.contourArea, reverse=True)[:4]:
        area = cv2.contourArea(cnt)
        if area < min_smoke_area:
            continue
        x, y, bw, bh = cv2.boundingRect(cnt)
        area_ratio = area / frame_area
        if area_ratio > 0.70:
            continue
        conf = round(min(0.92, 0.40 + min(0.52, area_ratio * 2.2)), 2)
        if conf >= smoke_conf:
            has_smoke = True
            max_smoke_conf = max(max_smoke_conf, conf)
            cv2.rectangle(annotated, (x, y), (x + bw, y + bh), (255, 165, 0), 2)
            cv2.putText(
                annotated,
                f"Smoke {conf:.2f}",
                (x, max(20, y - 6)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.6,
                (255, 165, 0),
                2,
                cv2.LINE_AA,
            )

    return annotated, has_fire, has_smoke, max_fire_conf, max_smoke_conf


def _get_model():
    """Lazy-load PyTorch and YOLO model once on first stream to stay within 512MB RAM."""
    global model, _torch_module, _model_loaded
    if _model_loaded:
        return model, _torch_module

    with _model_lock:
        if _model_loaded:
            return model, _torch_module
        try:
            import torch
            from ultralytics import YOLO

            try:
                torch.set_num_threads(1)
                torch.set_num_interop_threads(1)
            except Exception:
                pass

            device = 'cuda' if torch.cuda.is_available() else 'cpu'
            logger.info(f'Utilisation du device: {device}')

            for path in MODEL_PATHS:
                if path and path.exists():
                    try:
                        model = YOLO(str(path)).to(device)
                        logger.info(f'Modèle YOLO chargé avec succès depuis: {path}')
                        break
                    except Exception as e:
                        logger.error(f'Erreur lors du chargement du modèle depuis {path}: {e}')

            if model is None:
                logger.warning("Modèle YOLO non trouvé. La détection d'objets sera désactivée.")
                logger.warning(f'Chemins vérifiés: {MODEL_PATHS}')

            _torch_module = torch
        except Exception as e:
            logger.error(f"Erreur lors de l'initialisation PyTorch/YOLO: {e}")
            model = None
            _torch_module = None
        finally:
            _model_loaded = True

    return model, _torch_module


active_cameras = {}
active_fire_states = {}  # Lưu trữ cam_id: timestamp lần cuối phát hiện lửa/khói (debounce)

def _resolve_video_source(raw_url):
    """Resolve local file paths across fire_detection/ and parent repo dir, or return stream URL/index."""
    clean_url = str(raw_url).strip().strip('"').strip("'")
    if clean_url.isdigit():
        return int(clean_url), False

    lower_url = clean_url.lower()
    if lower_url.startswith(('rtsp://', 'rtsps://', 'http://', 'https://', 'rtmp://')):
        return clean_url, False

    video_exts = {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.m4v'}
    filename = Path(clean_url.replace('\\', '/')).name
    candidates = [
        Path(clean_url),
        BASE_DIR / clean_url,
        BASE_DIR.parent / clean_url,
        BASE_DIR / filename,
        BASE_DIR.parent / filename,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.resolve()), True

    is_file = Path(clean_url).suffix.lower() in video_exts
    return clean_url, is_file


class VideoCamera:
    """
    Quản lý luồng video camera UAV với mô hình phát hiện lửa/khói YOLO.
    Hỗ trợ cấu hình động (SystemSetting), gom cụm cảnh báo theo video timestamp (CAP_PROP_POS_MSEC),
    lọc khung hình duy trì (persistence frames) và tự động nâng cấp sự cố (Khói -> Lửa & Khói).
    """
    def __init__(self, rtsp_url, cam_name, cam_id=None):
        self.rtsp_url = rtsp_url
        self.cam_name = cam_name
        self.cam_id = int(cam_id) if cam_id is not None and str(cam_id).isdigit() else cam_id
        
        # Cấu hình AI mặc định (sẽ được tự động đồng bộ từ SystemSetting)
        self.fire_conf = 0.45
        self.smoke_conf = 0.35
        self.persistence_frames = 3
        self.gap_seconds = 15.0
        self._last_settings_load_time = 0.0

        # Trạng thái phát hiện thời gian thực & bộ đệm persistence
        self.consecutive_detection_frames = 0
        self.consecutive_empty_frames = 0
        self.is_fire_detected = False
        self.last_fire_wall_time = 0.0
        self.active_alert_data = None

        # Trạng thái gom cụm sự cố theo Video Timestamp (Mốc thời gian clip UAV)
        self.last_video_sec = 0.0
        self.current_incident_alert_id = None
        self.current_incident_start_sec = 0.0
        self.current_incident_end_sec = 0.0
        self.current_incident_label = ''
        self.start_wall_time = time.time()

        video_source, self.is_file = _resolve_video_source(self.rtsp_url)
        if isinstance(video_source, str):
            self.rtsp_url = video_source

        if self.cam_id:
            active_cameras[self.cam_id] = self

        self.video = cv2.VideoCapture(video_source)
        self.video.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self.fps = self.video.get(cv2.CAP_PROP_FPS) or 25.0
        if self.fps <= 0 or self.fps > 120:
            self.fps = 25.0

        self.grabbed, raw_frame = self.video.read()
        self.frame = self._resize_if_needed(raw_frame) if self.grabbed and raw_frame is not None else None
        self.running = True
        self._frame_counter = 0
        
        # Quản lý tự động kết nối lại
        self.reconnect_attempts = 0
        self.max_reconnect_attempts = 5
        self.reconnect_delay = 5

        # Tải cấu hình AI ban đầu
        self.sync_system_settings()

        # Thread đọc khung hình nền
        threading.Thread(target=self.update, args=(), daemon=True).start()

    def _resize_if_needed(self, frame):
        """Giảm kích thước khung hình nếu độ phân giải quá cao (như 4K/2K) để tối ưu YOLO và streaming."""
        if frame is None:
            return None
        h, w = frame.shape[:2]
        max_w, max_h = (640, 360) if IS_RENDER else (854, 480)
        if w > max_w or h > max_h:
            scale = min(max_w / w, max_h / h)
            new_w, new_h = int(w * scale), int(h * scale)
            return cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)
        return frame

    def sync_system_settings(self):
        """Đồng bộ cấu hình AI động từ CSDL SystemSetting."""
        now = time.time()
        if now - self._last_settings_load_time < 3.0:
            return
        self._last_settings_load_time = now
        try:
            from projects.models import SystemSetting
            settings = SystemSetting.get_settings()
            self.fire_conf = settings.fire_conf
            self.smoke_conf = settings.smoke_conf
            self.persistence_frames = settings.persistence_frames
            self.gap_seconds = settings.gap_seconds
        except Exception as e:
            logger.debug(f"Không thể tải SystemSetting: {e}")

    def __del__(self):
        """Giải phóng tài nguyên camera khi đối tượng bị hủy."""
        logger.info(f"Giải phóng tài nguyên cho camera {self.cam_name}")
        self.running = False
        if hasattr(self, 'video') and self.video.isOpened():
            self.video.release()
        if hasattr(self, 'cam_id') and self.cam_id:
            if active_cameras.get(self.cam_id) is self:
                active_cameras.pop(self.cam_id, None)

    def trigger_new_incident(self, frame_bgr, conf, label, video_sec):
        """Khởi tạo một cảnh báo sự cố mới trong CSDL (theo cụm video timestamp)."""
        self.current_incident_end_sec = video_sec
        self.current_incident_start_sec = video_sec
        self.current_incident_label = label
        
        threading.Thread(
            target=self._save_new_alert,
            args=(frame_bgr, conf, label, video_sec),
            daemon=True
        ).start()

    def _save_new_alert(self, frame_bgr, conf, label, video_sec):
        try:
            from datetime import datetime
            from django.utils import timezone
            from django.conf import settings
            from projects.models import Cam, Alert, MonitoringSession

            cam = Cam.objects.filter(cam_ID=self.cam_id).first()
            if not cam:
                return

            # Tìm hoặc tạo phiên giám sát hoạt động
            session = MonitoringSession.objects.filter(camera=cam, status=MonitoringSession.STATUS_ACTIVE).first()
            if not session and cam.name_zone:
                session = MonitoringSession.objects.create(
                    project=cam.name_zone.name_project,
                    zone=cam.name_zone,
                    camera=cam,
                    status=MonitoringSession.STATUS_ACTIVE
                )

            evidences_dir = Path(settings.MEDIA_ROOT) / 'evidences'
            evidences_dir.mkdir(parents=True, exist_ok=True)

            timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"snapshot_cam_{self.cam_id}_{timestamp_str}.jpg"
            file_path = evidences_dir / filename
            cv2.imwrite(str(file_path), frame_bgr)

            conf_val = round(conf * 100.0, 1) if conf <= 1.0 else round(conf, 1)
            rel_path = f"evidences/{filename}"

            alert = Alert.objects.create(
                camera=cam,
                session=session,
                video_timestamp=round(video_sec, 2),
                class_label=label,
                confidence_score=conf_val,
                evidence_image=rel_path,
                status=Alert.STATUS_NEW
            )

            self.current_incident_alert_id = alert.id
            self.active_alert_data = {
                'id': alert.id,
                'label': alert.class_label,
                'confidence': f"{conf_val}%",
                'time': timezone.localtime(alert.detected_at).strftime("%H:%M:%S"),
                'video_time': f"{int(video_sec)}s",
                'evidence_url': f"/media/{rel_path}"
            }

            if session:
                session.total_alerts += 1
                session.save(update_fields=['total_alerts'])

            logger.info(f"[ALERT CREATED] Alert #{alert.id} | Cam={self.cam_name} | Label={label} | VideoSec={video_sec:.1f}s | Conf={conf_val}%")
        except Exception as e:
            logger.error(f"Lỗi khi lưu sự cố mới: {e}", exc_info=True)

    def escalate_current_incident(self, frame_bgr, conf, label, video_sec):
        """Nâng cấp sự cố đang diễn ra (ví dụ: Khói phát triển thành Khói & Lửa)."""
        self.current_incident_label = label
        alert_id = self.current_incident_alert_id
        if not alert_id:
            return

        threading.Thread(
            target=self._escalate_alert,
            args=(alert_id, frame_bgr, conf, label, video_sec),
            daemon=True
        ).start()

    def _escalate_alert(self, alert_id, frame_bgr, conf, label, video_sec):
        try:
            from datetime import datetime
            from django.utils import timezone
            from django.conf import settings
            from projects.models import Alert

            alert = Alert.objects.filter(id=alert_id).first()
            if not alert:
                return

            evidences_dir = Path(settings.MEDIA_ROOT) / 'evidences'
            evidences_dir.mkdir(parents=True, exist_ok=True)
            timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"escalate_cam_{self.cam_id}_{timestamp_str}.jpg"
            file_path = evidences_dir / filename
            cv2.imwrite(str(file_path), frame_bgr)

            conf_val = round(conf * 100.0, 1) if conf <= 1.0 else round(conf, 1)
            rel_path = f"evidences/{filename}"

            alert.class_label = label
            if conf_val > alert.confidence_score:
                alert.confidence_score = conf_val
            alert.evidence_image = rel_path
            alert.note = f"Tự động nâng cấp lúc video {int(video_sec)}s: Phát hiện bùng phát lửa sau khói."
            alert.save(update_fields=['class_label', 'confidence_score', 'evidence_image', 'note'])

            self.active_alert_data = {
                'id': alert.id,
                'label': alert.class_label,
                'confidence': f"{alert.confidence_percent}%",
                'time': timezone.localtime(alert.detected_at).strftime("%H:%M:%S"),
                'video_time': f"{int(video_sec)}s",
                'evidence_url': f"/media/{rel_path}"
            }
            logger.info(f"[ALERT ESCALATED] Alert #{alert.id} nâng cấp thành '{label}' tại video {video_sec:.1f}s")
        except Exception as e:
            logger.error(f"Lỗi khi nâng cấp sự cố: {e}", exc_info=True)

    def get_active_alert_info(self):
        """Trả về thông tin sự cố đang kích hoạt cảnh báo cho API polling."""
        return self.active_alert_data

    def get_frame(self):
        """
        Trích xuất một khung hình, chạy phát hiện YOLO theo cấu hình động,
        áp dụng gom cụm Video Timestamp và trả về JPEG bytes.
        """
        if not self.grabbed or self.frame is None:
            return None

        try:
            # Clone frame để xử lý an toàn đa luồng
            frame_to_process = self.frame.copy()

            # Đồng bộ cấu hình AI định kỳ từ CSDL
            self.sync_system_settings()

            # Tính mốc thời gian trong video UAV (giây)
            video_sec = self.video.get(cv2.CAP_PROP_POS_MSEC) / 1000.0
            if video_sec <= 0:
                fps = self.fps or 25.0
                frame_pos = self.video.get(cv2.CAP_PROP_POS_FRAMES)
                video_sec = (frame_pos / fps) if fps > 0 else (time.time() - self.start_wall_time)

            # Phát hiện video lặp lại (Loop) -> Reset sạch trạng thái cụm cảnh báo cho vòng lặp mới
            if self.last_video_sec > 5.0 and video_sec < (self.last_video_sec - 5.0):
                logger.info(f"[VIDEO LOOP] Camera {self.cam_name}: Video đã phát lại từ đầu ({video_sec:.1f}s < {self.last_video_sec:.1f}s). Reset trạng thái gom cụm.")
                self.current_incident_alert_id = None
                self.current_incident_end_sec = 0.0
                self.consecutive_detection_frames = 0
            self.last_video_sec = video_sec

            has_fire = False
            has_smoke = False
            max_fire_conf = 0.0
            max_smoke_conf = 0.0
            detection_active = False

            if DETECTOR_MODE == "opencv":
                res_plotted, has_fire, has_smoke, max_fire_conf, max_smoke_conf = _detect_fire_smoke_opencv(
                    frame_to_process,
                    fire_conf=self.fire_conf,
                    smoke_conf=self.smoke_conf,
                )
                detection_active = True
            else:
                yolo_model, torch_mod = _get_model()
                if yolo_model and torch_mod:
                    min_conf = min(self.fire_conf, self.smoke_conf)
                    infer_size = 320 if IS_RENDER else 416
                    res_plotted = frame_to_process.copy()
                    with _predict_lock, torch_mod.no_grad():
                        results = yolo_model.predict(frame_to_process, conf=min_conf, imgsz=infer_size, verbose=False)
                        boxes = results[0].boxes

                        for b in boxes:
                            c_id = int(b.cls[0].item())
                            raw_name = str(yolo_model.names.get(c_id, ''))
                            c_name = raw_name.lower()
                            c_conf = float(b.conf[0].item())
                            x1, y1, x2, y2 = [int(v) for v in b.xyxy[0].tolist()]

                            if 'fire' in c_name and c_conf >= self.fire_conf:
                                has_fire = True
                                max_fire_conf = max(max_fire_conf, c_conf)
                                cv2.rectangle(res_plotted, (x1, y1), (x2, y2), (0, 0, 255), 2)
                                cv2.putText(
                                    res_plotted, f"Fire {c_conf:.2f}", (x1, max(20, y1 - 6)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 255), 2, cv2.LINE_AA
                                )
                            elif 'smoke' in c_name and c_conf >= self.smoke_conf:
                                has_smoke = True
                                max_smoke_conf = max(max_smoke_conf, c_conf)
                                cv2.rectangle(res_plotted, (x1, y1), (x2, y2), (255, 165, 0), 2)
                                cv2.putText(
                                    res_plotted, f"Smoke {c_conf:.2f}", (x1, max(20, y1 - 6)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 165, 0), 2, cv2.LINE_AA
                                )

                        del results

                    self._frame_counter = getattr(self, '_frame_counter', 0) + 1
                    gc_interval = 15 if IS_RENDER else 30
                    if self._frame_counter % gc_interval == 0:
                        gc.collect()
                    detection_active = True
                else:
                    res_plotted = frame_to_process

            if detection_active:

                is_detected_in_frame = has_fire or has_smoke

                if is_detected_in_frame:
                    self.consecutive_detection_frames += 1
                    self.consecutive_empty_frames = 0
                else:
                    self.consecutive_empty_frames += 1
                    self.consecutive_detection_frames = max(0, self.consecutive_detection_frames - 1)

                # Kiểm tra điều kiện duy trì (Persistence frames)
                is_persistent = (self.consecutive_detection_frames >= self.persistence_frames)

                if is_persistent:
                    self.is_fire_detected = True
                    self.last_fire_wall_time = time.time()
                    if self.cam_id:
                        active_fire_states[self.cam_id] = self.last_fire_wall_time
                        active_cameras[self.cam_id] = self

                    max_conf = max(max_fire_conf, max_smoke_conf)
                    if has_fire and has_smoke:
                        current_label = 'Lửa & Khói (Fire & Smoke)'
                    elif has_fire:
                        current_label = 'Lửa (Fire)'
                    else:
                        current_label = 'Khói (Smoke)'

                    # Kiểm tra gom cụm sự cố theo Video Timestamp:
                    # Nếu chưa có sự cố hoặc khoảng lặng video vượt quá gap_seconds -> tạo sự cố mới
                    is_new_incident = (
                        self.current_incident_alert_id is None or 
                        (video_sec - self.current_incident_end_sec > self.gap_seconds)
                    )

                    if is_new_incident:
                        self.trigger_new_incident(res_plotted.copy(), max_conf, current_label, video_sec)
                    else:
                        # Vẫn trong cùng sự cố: Cập nhật mốc kết thúc
                        self.current_incident_end_sec = video_sec
                        # Nâng cấp nếu trước đó chỉ có khói và bây giờ phát hiện thêm lửa
                        if has_fire and ('Lửa' not in self.current_incident_label):
                            self.escalate_current_incident(res_plotted.copy(), max_conf, current_label, video_sec)
                else:
                    # Debounce 5s để tránh chớp nháy tắt cảnh báo nếu mất dấu 1-2 frames
                    if (time.time() - getattr(self, 'last_fire_wall_time', 0)) < 5.0:
                        self.is_fire_detected = True
                    else:
                        self.is_fire_detected = False
                        if self.cam_id and self.cam_id in active_fire_states:
                            if time.time() - active_fire_states.get(self.cam_id, 0) > 5.0:
                                active_fire_states.pop(self.cam_id, None)

            _, jpeg = cv2.imencode('.jpg', res_plotted, [cv2.IMWRITE_JPEG_QUALITY, 90])
            return jpeg.tobytes()

        except Exception as e:
            logger.error(f'Lỗi khi xử lý frame camera {self.cam_name}: {e}')
            return None

    def update(self):
        """
        Met à jour le flux vidéo en continu dans un thread séparé.
        """
        while self.running:
            if not self.video.isOpened():
                logger.warning(f"Le flux vidéo pour {self.cam_name} n'est pas ouvert. Tentative de reconnexion.")
                self.reconnect()
                time.sleep(1)
                continue

            try:
                grabbed, frame = self.video.read()
                if not grabbed:
                    # If reading a video file, loop back to the beginning
                    if self.is_file:
                        self.video.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        grabbed, frame = self.video.read()

                    if not grabbed:
                        logger.warning(f'Impossible de lire une frame depuis {self.rtsp_url}')
                        self.reconnect()
                    else:
                        self.frame = self._resize_if_needed(frame)
                        self.grabbed = grabbed
                        self.reconnect_attempts = 0
                else:
                    self.frame = self._resize_if_needed(frame)
                    self.grabbed = grabbed
                    self.reconnect_attempts = 0
            except Exception as e:
                logger.error(f'Erreur lors de la lecture du flux pour {self.cam_name}: {e}')
                self.reconnect()
            
            # Điều tiết tốc độ khung hình phù hợp nguồn video
            if self.is_file:
                time.sleep(max(0.015, 1.0 / self.fps))
            else:
                time.sleep(0.01)

    def reconnect(self):
        """
        Tente de se reconnecter à la caméra en cas d'erreur.
        """
        if self.reconnect_attempts >= self.max_reconnect_attempts:
            logger.error(f'Nombre maximal de tentatives de reconnexion atteint pour {self.cam_name}. Arrêt du flux.')
            self.running = False
            return
            
        self.reconnect_attempts += 1
        logger.info(f'Tentative de reconnexion {self.reconnect_attempts}/{self.max_reconnect_attempts} pour {self.cam_name} dans {self.reconnect_delay}s...')
        
        time.sleep(self.reconnect_delay)
        
        try:
            if self.video.isOpened():
                self.video.release()
            video_source, self.is_file = _resolve_video_source(self.rtsp_url)
            self.video = cv2.VideoCapture(video_source)
            self.video.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            grabbed, frame = self.video.read()
            if grabbed:
                logger.info(f'Reconnexion réussie pour {self.cam_name}')
                self.frame = self._resize_if_needed(frame)
                self.grabbed = grabbed
                self.reconnect_attempts = 0
        except Exception as e:
            logger.error(f'Erreur lors de la reconnexion à {self.cam_name}: {e}')


def gen(camera):
    """
    Générateur cho luồng video multipart HTTP streaming.
    """
    try:
        while camera.running:
            frame = camera.get_frame()
            if frame:
                yield (b'--frame\r\n'
                       b'Content-Type: image/jpeg\r\n\r\n' + frame + b'\r\n\r\n')
            else:
                time.sleep(0.04)
    except GeneratorExit:
        logger.debug(f'Client ngắt kết nối khỏi stream {camera.cam_name}')
    except Exception as e:
        logger.error(f'Lỗi luồng stream camera {camera.cam_name}: {e}')
