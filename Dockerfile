# The browser interface is built in its own stage; only the static output ships.
# Base images are pinned by digest, with the version they were in a comment (#385): two builds of one commit start from the same bytes.
# Dependabot proposes the updates (.github/dependabot.yml).
# node 26.13.1
FROM node:26-slim@sha256:0266f6c9d930c7e62881a56f737231ea23fc02b0e96703da0784a09032f71389 AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

# python 3.14.10
FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NVR_DB_PATH=/data/nvr.sqlite3

WORKDIR /app
COPY requirements.txt .
# The base image's own packages are upgraded too, so a rebuild (weekly, #548) carries Debian's security fixes, not only those of the packages installed here
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates smartmontools \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --require-hashes -r requirements.txt \
    && mkdir -p /opt/nvr/models /opt/nvr/models/plates /opt/nvr/models/pose /opt/nvr/models/faces \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://storage.openvinotoolkit.org/repositories/open_model_zoo/2021.4/models_bin/2/person-vehicle-bike-detection-2004/FP32/person-vehicle-bike-detection-2004.xml -o /opt/nvr/models/person-vehicle-bike-detection-2004.xml \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://storage.openvinotoolkit.org/repositories/open_model_zoo/2021.4/models_bin/2/person-vehicle-bike-detection-2004/FP32/person-vehicle-bike-detection-2004.bin -o /opt/nvr/models/person-vehicle-bike-detection-2004.bin \
    && echo '408e2a556cc935a59b765cb72045fb7c5f8071c4b0f2c5433711c2b38ff085d8  /opt/nvr/models/person-vehicle-bike-detection-2004.xml' | sha256sum -c - \
    && echo 'de10beb5a811bd1b38c828b4060898c32502c4919488fd7100269cbdc7595e08  /opt/nvr/models/person-vehicle-bike-detection-2004.bin' | sha256sum -c - \
    # Licence plate models by region (docs/licence-plates.md); the list is app/plate_models.py's and a test keeps the two the same.
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://github.com/ankandrew/open-image-models/releases/download/assets/yolo-v9-t-640-license-plates-end2end.onnx -o /opt/nvr/models/plates/yolo-v9-t-640-license-plates-end2end.onnx \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://github.com/ankandrew/cnn-ocr-lp/releases/download/arg-plates/global_mobile_vit_v2_ocr.onnx -o /opt/nvr/models/plates/global_mobile_vit_v2_ocr.onnx \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://github.com/ankandrew/cnn-ocr-lp/releases/download/arg-plates/global_mobile_vit_v2_ocr_config.yaml -o /opt/nvr/models/plates/global_mobile_vit_v2_ocr_config.yaml \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://github.com/ankandrew/cnn-ocr-lp/releases/download/arg-plates/european_mobile_vit_v2_ocr.onnx -o /opt/nvr/models/plates/european_mobile_vit_v2_ocr.onnx \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://github.com/ankandrew/cnn-ocr-lp/releases/download/arg-plates/european_mobile_vit_v2_ocr_config.yaml -o /opt/nvr/models/plates/european_mobile_vit_v2_ocr_config.yaml \
    && echo 'c3c1026ca7d0585dd88084d68182dd897113712fa734ae1557ca70174440c076  /opt/nvr/models/plates/yolo-v9-t-640-license-plates-end2end.onnx' | sha256sum -c - \
    && echo 'e2fe5946c02e73901f73d21b3b7223a0c3e3b02059d4964fbf279b01af38d63c  /opt/nvr/models/plates/global_mobile_vit_v2_ocr.onnx' | sha256sum -c - \
    && echo '202b90f2a1f3a0d486b8f1fbd5cdc2f19f4f4881a094f086b983976ed3108aaf  /opt/nvr/models/plates/global_mobile_vit_v2_ocr_config.yaml' | sha256sum -c - \
    && echo '5f388f57ddec318d38d17e420d292f5a049595bec93f111838903f6617f6943f  /opt/nvr/models/plates/european_mobile_vit_v2_ocr.onnx' | sha256sum -c - \
    && echo '202b90f2a1f3a0d486b8f1fbd5cdc2f19f4f4881a094f086b983976ed3108aaf  /opt/nvr/models/plates/european_mobile_vit_v2_ocr_config.yaml' | sha256sum -c - \
    # The pose model for fall detection (docs/fall-detection.md; app/pose_models.py): MediaPipe Pose Landmarker lite, Apache-2.0, version 1 of the file (not "latest": #549). Only the landmark model is unpacked from the bundle.
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task -o /opt/nvr/models/pose/pose_landmarker_lite.task \
    && echo '59929e1d1ee95287735ddd833b19cf4ac46d29bc7afddbbf6753c459690d574a  /opt/nvr/models/pose/pose_landmarker_lite.task' | sha256sum -c - \
    && python -c "import zipfile; open('/opt/nvr/models/pose/pose_landmarks_detector.tflite','wb').write(zipfile.ZipFile('/opt/nvr/models/pose/pose_landmarker_lite.task').read('pose_landmarks_detector.tflite'))" \
    && echo 'ad6cfd3c903eb31a4ee788b809e45ecf9fa69923b69b9f3f2d9ae616ff433e58  /opt/nvr/models/pose/pose_landmarks_detector.tflite' | sha256sum -c - \
    && rm /opt/nvr/models/pose/pose_landmarker_lite.task \
    # The face models for the face watch (docs/face-watch.md; app/face_models.py): OpenCV Zoo's YuNet (MIT) and SFace (Apache-2.0) at a fixed commit (not the main branch: #549), kept in step with that registry by a test.
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://media.githubusercontent.com/media/opencv/opencv_zoo/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_detection_yunet/face_detection_yunet_2023mar.onnx -o /opt/nvr/models/faces/face_detection_yunet_2023mar.onnx \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 2 https://media.githubusercontent.com/media/opencv/opencv_zoo/48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_recognition_sface/face_recognition_sface_2021dec.onnx -o /opt/nvr/models/faces/face_recognition_sface_2021dec.onnx \
    && echo '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4  /opt/nvr/models/faces/face_detection_yunet_2023mar.onnx' | sha256sum -c - \
    && echo '0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79  /opt/nvr/models/faces/face_recognition_sface_2021dec.onnx' | sha256sum -c - \
    && groupadd --system --gid 10001 nvr \
    && useradd --system --uid 10001 --gid nvr --home-dir /nonexistent nvr \
    && mkdir -p /data /secrets /recordings /recordings/archive /backups \
    && chown -R nvr:nvr /app /data /secrets /recordings /backups /opt/nvr/models
COPY --chown=nvr:nvr app ./app
COPY --from=web --chown=nvr:nvr /app/web_dist ./app/web_dist
COPY --chown=nvr:nvr scripts ./scripts
# The licence statement and the third-party notices (#552): FFmpeg (GPL as Debian builds it) and each model, with its licence and source
COPY LICENSE THIRD_PARTY_NOTICES.md ./
# The commit this image was built from (CI passes it): the Updates page names the exact image to go back to by it (#540).
# Set last, so a new commit does not rebuild the layers above.
ARG NVR_BUILD_COMMIT=""
ENV NVR_BUILD_COMMIT=${NVR_BUILD_COMMIT}
USER nvr
EXPOSE 8280
# The start period covers an upgrade: before a schema change the NVR copies the database, and backs it up when backups are on, and answers
# nothing until that is done (about a minute and a half for a 1.2 GB database on a slow disk). Kept the same in compose.yaml (#418).
HEALTHCHECK --interval=30s --timeout=5s --start-period=300s --retries=3 \
  CMD python -m app.healthcheck
CMD ["python", "-m", "app.entrypoint"]
