import glob
import os
import time
import threading
import cv2

FRONT_SOURCE = "/dev/cam_front"
REAR_SOURCE  = "/dev/cam_rear"

FRONT_DIR = "imgForward"
REAR_DIR  = "imgRear"

FRONT_WIDTH, FRONT_HEIGHT = 1920, 1080
REAR_WIDTH, REAR_HEIGHT   = 1280, 720

TARGET_LIGHT = 115
LIGHT_GAP    = 20
MIN_EXPOSURE = 40
MAX_EXPOSURE = 2000 # prev 2000

cap = None
latest_frame = None
frame_lock = threading.Lock()
cam_ready = False
exposure = 600 #prev 350


def test():
    print("Call capture Work!")


def grab_loop():
    """Continuously drains front camera buffer so latest_frame is always live."""
    global latest_frame, cam_ready, exposure
    count = 0

    while cam_ready and cap is not None and cap.isOpened():
        ret, frame = cap.read()
        if ret and frame is not None:
            with frame_lock:
                latest_frame = frame

            count += 1
            if count % 10 == 0:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                light = gray.mean()
                if light < (TARGET_LIGHT - LIGHT_GAP) and exposure < MAX_EXPOSURE:
                    exposure = min(MAX_EXPOSURE, exposure + 40)
                    cap.set(cv2.CAP_PROP_EXPOSURE, exposure)
                elif light > (TARGET_LIGHT + LIGHT_GAP) and exposure > MIN_EXPOSURE:
                    exposure = max(MIN_EXPOSURE, exposure - 40)
                    cap.set(cv2.CAP_PROP_EXPOSURE, exposure)
        else:
            time.sleep(0.005)


def init_camera():
    """Opens and configures /dev/cam_front once, then starts background reader."""
    global cap, latest_frame, cam_ready, exposure
    if cam_ready and cap is not None and cap.isOpened():
        return True

    cap = cv2.VideoCapture(FRONT_SOURCE, cv2.CAP_V4L2)
    if not cap.isOpened():
        print(f"Error: Could not open front camera: {FRONT_SOURCE}")
        return False

    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, FRONT_WIDTH)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, FRONT_HEIGHT)
    cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)
    cap.set(cv2.CAP_PROP_CONTRAST, 100)
    cap.set(cv2.CAP_PROP_BRIGHTNESS, 150)
    cap.set(cv2.CAP_PROP_EXPOSURE, exposure)

    for _ in range(5):
        ret, frame = cap.read()
        if ret and frame is not None:
            with frame_lock:
                latest_frame = frame

    cam_ready = True
    threading.Thread(target=grab_loop, daemon=True).start()
    print(f"[CAMERA READY] {FRONT_SOURCE} locked open & streaming 1080p.")
    return True


def _snap_rear_once():
    """Briefly frees the shared USB hub from front cam, snaps rear cam, then restores front cam."""
    global cap, cam_ready
    if not os.path.exists(REAR_SOURCE):
        return None

    # 1. Pause & release front camera so the shared USB 2.0 hub is free
    cam_ready = False
    time.sleep(0.03)
    if cap is not None:
        cap.release()
        cap = None

    # 2. Open rear camera, grab frame, and close it
    rear_frame = None
    r_cap = cv2.VideoCapture(REAR_SOURCE, cv2.CAP_V4L2)
    if r_cap.isOpened():
        r_cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        r_cap.set(cv2.CAP_PROP_FRAME_WIDTH, REAR_WIDTH)
        r_cap.set(cv2.CAP_PROP_FRAME_HEIGHT, REAR_HEIGHT)
        for _ in range(4):
            ret, frm = r_cap.read()
            if ret and frm is not None:
                rear_frame = frm
        r_cap.release()

    # 3. Reopen front camera immediately
    init_camera()
    return rear_frame


def capture_image():
    os.makedirs(FRONT_DIR, exist_ok=True)
    os.makedirs(REAR_DIR, exist_ok=True)

    if not init_camera():
        return None

    # 1. Grab & save FRONT image first
    front_files = glob.glob(os.path.join(FRONT_DIR, "front_*.jpg"))
    front_path = os.path.join(FRONT_DIR, f"front_{len(front_files) + 1:04d}.jpg")

    with frame_lock:
        f_copy = None if latest_frame is None else latest_frame.copy()

    if f_copy is None:
        print("Error: No front frame available.")
        return None

    cv2.imwrite(front_path, f_copy)

    # 2. Snap & save REAR image right after
    rear_files = glob.glob(os.path.join(REAR_DIR, "rear_*.jpg"))
    rear_path = os.path.join(REAR_DIR, f"rear_{len(rear_files) + 1:04d}.jpg")

    r_copy = _snap_rear_once()
    if r_copy is not None:
        cv2.imwrite(rear_path, r_copy)
        print(f"Saved front then rear: {front_path} -> {rear_path}")
    else:
        print(f"Saved front only (rear camera busy/unplugged): {front_path}")

    return front_path


if __name__ == "__main__":
    capture_image()
    cam_ready = False
    time.sleep(0.05)
    if cap is not None:
        cap.release()