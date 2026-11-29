import os
import glob
import cv2
import numpy as np
from ultralytics import YOLO

os.makedirs("moon_ds/images/train", exist_ok=True)
os.makedirs("moon_ds/labels/train", exist_ok=True)

imgs = sorted(glob.glob("imgForward/front_*.jpg"))
print(f"Found {len(imgs)} images in imgForward/ to auto-label...")

if len(imgs) == 0:
    print("[ERROR] No images found in imgForward/! Capture some frames with 'c' mode first.")
    exit(1)

valid_count = 0
for idx, path in enumerate(imgs):
    img = cv2.imread(path)
    if img is None:
        continue
    h, w = img.shape[:2]

    # 1. Mask out background room clutter (keeps only the panel/mat region)
    roi_mask = np.zeros((h, w), dtype=np.uint8)
    roi_poly = np.array([
        [int(w * 0.25), int(h * 0.14)],
        [int(w * 0.72), int(h * 0.14)],
        [int(w * 0.98), int(h * 0.72)],
        [int(w * 0.00), int(h * 0.72)],
    ], dtype=np.int32)
    cv2.fillPoly(roi_mask, [roi_poly], 255)

    # 2. Isolate WHITE tape only (High Value/Brightness + Low Saturation -> rejects blue mat!)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    white_tape = cv2.inRange(hsv, (0, 0, 185), (180, 65, 255))
    white_tape = cv2.bitwise_and(white_tape, white_tape, mask=roi_mask)

    # Clean up tiny speckles and connect tape segments
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    white_tape = cv2.morphologyEx(white_tape, cv2.MORPH_CLOSE, kernel)

    contours, _ = cv2.findContours(white_tape, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    label_lines = []
    for cnt in contours:
        if cv2.contourArea(cnt) < 200:
            continue
        eps = 0.01 * cv2.arcLength(cnt, True)
        approx = cv2.approxPolyDP(cnt, eps, True).reshape(-1, 2)
        if len(approx) >= 3:
            coords = " ".join([f"{x / w:.6f} {y / h:.6f}" for x, y in approx])
            label_lines.append(f"0 {coords}")

    if not label_lines:
        print(f"  [SKIP] {os.path.basename(path)} — no clear white border tape found")
        continue

    # 3. Add synthetic crater/texture noise so the AI learns to ignore rough bumps
    noisy_img = img.copy()
    rng = np.random.default_rng(idx)
    for _ in range(250):
        cx, cy = int(rng.integers(0, w)), int(rng.integers(0, h))
        r = int(rng.integers(1, 5))
        shade = int(rng.integers(40, 140))
        cv2.circle(noisy_img, (cx, cy), r, (shade, shade, shade), -1)

    out_name = f"frame_{idx:04d}"
    cv2.imwrite(f"moon_ds/images/train/{out_name}.jpg", noisy_img)
    with open(f"moon_ds/labels/train/{out_name}.txt", "w") as f:
        f.write("\n".join(label_lines))
    valid_count += 1

print(f"Auto-labeled {valid_count} valid frames.")
if valid_count == 0:
    print("[ERROR] 0 frames had valid white tape labels. Check lighting or capture more frames.")
    exit(1)

# 4. Write dataset.yaml
ds_abs_path = os.path.abspath("moon_ds")
with open("moon_ds/dataset.yaml", "w") as f:
    f.write(f"path: {ds_abs_path}\ntrain: images/train\nval: images/train\nnames:\n  0: panel_border\n")

# 5. Train YOLOv8n-seg with lighting/angle augmentation & export to ONNX
os.makedirs("ai_data", exist_ok=True)
model = YOLO("yolov8n-seg.pt")
model.train(
    data="moon_ds/dataset.yaml",
    epochs=60,
    imgsz=320,
    batch=4,
    device="cpu",
    hsv_v=0.5,
    degrees=12.0,
    fliplr=0.0,
)
exported_path = model.export(format="onnx", imgsz=320)

os.replace(exported_path, "ai_data/line_cleaner.onnx")
print("\n[SUCCESS] Real AI model saved to ai_data/line_cleaner.onnx!")