import os
import glob
import cv2
import numpy as np
from ultralytics import YOLO

# 1. Auto-build YOLO-seg dataset from your existing imgForward/ frames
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

    # Extract clean white tape lines as ground-truth segmentation polygons
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(gray, 190, 255, cv2.THRESH_BINARY)
    contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    label_lines = []
    for cnt in contours:
        if cv2.contourArea(cnt) < 150:
            continue
        eps = 0.01 * cv2.arcLength(cnt, True)
        approx = cv2.approxPolyDP(cnt, eps, True).reshape(-1, 2)
        if len(approx) >= 3:
            coords = " ".join([f"{x / w:.6f} {y / h:.6f}" for x, y in approx])
            label_lines.append(f"0 {coords}")

    if not label_lines:
        continue

    # Add synthetic moon-floor crater speckles to the training image so the AI learns to ignore them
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

print(f"Auto-labeled {valid_count} training frames with synthetic moon-crater noise.")

# 2. Write dataset.yaml using absolute path so YOLO finds it reliably
ds_abs_path = os.path.abspath("moon_ds")
with open("moon_ds/dataset.yaml", "w") as f:
    f.write(f"path: {ds_abs_path}\ntrain: images/train\nval: images/train\nnames:\n  0: panel_border\n")

# 3. Train YOLOv8n-seg on CPU and export directly to ai_data/line_cleaner.onnx
os.makedirs("ai_data", exist_ok=True)
model = YOLO("yolov8n-seg.pt")
model.train(data="moon_ds/dataset.yaml", epochs=35, imgsz=320, batch=8, device="cpu")
exported_path = model.export(format="onnx", imgsz=320)

os.replace(exported_path, "ai_data/line_cleaner.onnx")
print("\n[SUCCESS] Real AI model saved to ai_data/line_cleaner.onnx!")