import glob
import os
import time
import threading
import cv2

FRONT_SOURCE = "/dev/cam_front"
REAR_SOURCE  = "/dev/cam_rear"

FRONT_DIR = "imgForward"
REAR_DIR  = "imgRear"

# Keep exact resolutions you want
FRONT_WIDTH, FRONT_HEIGHT = 1920, 1080
REAR_WIDTH, REAR_HEIGHT   = 1280, 720

TARGET_LIGHT = 115
LIGHT_GAP    = 20
MIN_EXPOSURE = 40
MAX_EXPOSURE = 1200

cap = None
rear_cap = None
latest_frame = None
latest_rear_frame = None
frame_lock = threading.Lock()
cam_ready = False
rear_ready = False
exposure = 350


def test():
    print("Call capture Work!")


def _configure_v4l2(device_path, width, height):
    """Opens and configures a V4L2 camera with MJPG and manual exposure."""
    if not os.path.exists(device_path):
        return None
    c = cv2.VideoCapture(device_path, cv2.CAP_V4L2)
    if not c.isOpened():
        c.release()
        return None

    c.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    c.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    c.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    c.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)
    c.set(cv2.CAP_PROP_CONTRAST, 100)
    c.set(cv2.CAP_PROP_BRIGHTNESS, 150)
    c.set(cv2.CAP_PROP_EXPOSURE, exposure)
    return c


def grab_loop():
    """Continuously drains front & rear camera buffers in background."""
    global latest_frame, latest_rear_frame, cam_ready, exposure
    count = 0

    while cam_ready and cap is not None and cap.isOpened():
        ret_f, frame_f = cap.read()
        ret_r, frame_r = (rear_cap.read() if (rear_ready and rear_cap is not None) else (False, None))

        with frame_lock:
            if ret_f and frame_f is not None:
                latest_frame = frame_f
            if ret_r and frame_r is not None:
                latest_rear_frame = frame_r

        if ret_f and frame_f is not None:
            count += 1
            if count % 10 == 0:
                gray = cv2.cvtColor(frame_f, cv2.COLOR_BGR2GRAY)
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
    """Initializes /dev/cam_front (1080p) and /dev/cam_rear (720p) simultaneously."""
    global cap, rear_cap, latest_frame, latest_rear_frame, cam_ready, rear_ready
    if cam_ready and cap is not None and cap.isOpened():
        return True

    cap = _configure_v4l2(FRONT_SOURCE, FRONT_WIDTH, FRONT_HEIGHT)
    if cap is None:
        print(f"[ERROR] Could not open front camera: {FRONT_SOURCE}")
        return False

    rear_cap = _configure_v4l2(REAR_SOURCE, REAR_WIDTH, REAR_HEIGHT)
    rear_ready = (rear_cap is not None)

    # Flush initial frames and make sure BOTH cameras deliver a real frame before starting
    for _ in range(10):
        ret_f, f_img = cap.read()
        if ret_f and f_img is not None:
            with frame_lock:
                latest_frame = f_img

        if rear_ready:
            ret_r, r_img = rear_cap.read()
            if ret_r and r_img is not None:
                with frame_lock:
                    latest_rear_frame = r_img

        if latest_frame is not None and (not rear_ready or latest_rear_frame is not None):
            break
        time.sleep(0.05)

    cam_ready = True
    threading.Thread(target=grab_loop, daemon=True).start()
    print(f"[CAMERA READY] Front: {FRONT_SOURCE} (1080p) | Rear: {REAR_SOURCE if rear_ready else 'NOT FOUND'} (720p)")
    return True


def capture_image():
    os.makedirs(FRONT_DIR, exist_ok=True)
    if rear_ready:
        os.makedirs(REAR_DIR, exist_ok=True)

    if not init_camera():
        return None

    # Ensure imgRear directory exists once rear_ready is True after init_camera()
    if rear_ready:
        os.makedirs(REAR_DIR, exist_ok=True)

    front_files = glob.glob(os.path.join(FRONT_DIR, "front_*.jpg"))
    rear_files  = glob.glob(os.path.join(REAR_DIR, "rear_*.jpg"))

    front_path = os.path.join(FRONT_DIR, f"front_{len(front_files) + 1:04d}.jpg")
    rear_path  = os.path.join(REAR_DIR,  f"rear_{len(rear_files) + 1:04d}.jpg")

    with frame_lock:
        f_copy = None if latest_frame is None else latest_frame.copy()
        r_copy = None if latest_rear_frame is None else latest_rear_frame.copy()

    if f_copy is not None:
        cv2.imwrite(front_path, f_copy)
        if r_copy is not None:
            cv2.imwrite(rear_path, r_copy)
            print(f"Saved pair: {front_path} + {rear_path}")
        else:
            print(f"Saved front frame (rear read returned empty): {front_path}")
        return front_path
    else:
        print("Error: No frame available in buffer.")
        return None


if __name__ == "__main__":
    capture_image()