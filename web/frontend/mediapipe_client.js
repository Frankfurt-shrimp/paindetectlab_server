/**
 * mediapipe_client.js
 * -------------------
 * Thin wrapper around MediaPipe FaceLandmarker (Tasks API, CDN build).
 * Runs entirely in the browser on the laptop's CPU.
 *
 * Usage:
 *   const mpClient = new MediaPipeClient();
 *   await mpClient.init();
 *   // on each video frame:
 *   const landmarks = mpClient.detect(videoElement, timestampMs);
 *   mpClient.drawLandmarks(canvas2dCtx, landmarks, videoWidth, videoHeight);
 */

import {
  FaceLandmarker,
  FilesetResolver,
  DrawingUtils,
} from "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/vision_bundle.mjs";

export class MediaPipeClient {
  constructor() {
    this._landmarker = null;
    this._drawingUtils = null;
    this._ready = false;
  }

  get ready() { return this._ready; }

  async init() {
    const vision = await FilesetResolver.forVisionTasks(
      "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/wasm"
    );

    this._landmarker = await FaceLandmarker.createFromOptions(vision, {
      baseOptions: {
        modelAssetPath:
          "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task",
        delegate: "GPU",
      },
      outputFaceBlendshapes: false,
      outputFacialTransformationMatrixes: false,
      runningMode: "VIDEO",
      numFaces: 1,
    });

    this._ready = true;
  }

  /**
   * Detect face landmarks on a video frame.
   * @param {HTMLVideoElement} video
   * @param {number} timestampMs
   * @returns {Array} face landmarks (may be empty)
   */
  detect(video, timestampMs) {
    if (!this._ready) return [];
    try {
      const result = this._landmarker.detectForVideo(video, timestampMs);
      return result.faceLandmarks || [];
    } catch {
      return [];
    }
  }

  /**
   * Draw landmarks onto a 2D canvas context.
   * @param {CanvasRenderingContext2D} ctx
   * @param {Array} faceLandmarks
   * @param {number} width
   * @param {number} height
   */
  drawLandmarks(ctx, faceLandmarks, width, height) {
    if (!this._ready || faceLandmarks.length === 0) return;
    if (!this._drawingUtils) {
      this._drawingUtils = new DrawingUtils(ctx);
    }
    for (const landmarks of faceLandmarks) {
      this._drawingUtils.drawConnectors(
        landmarks,
        FaceLandmarker.FACE_LANDMARKS_TESSELATION,
        { color: "#30C030", lineWidth: 0.5 }
      );
      this._drawingUtils.drawConnectors(
        landmarks,
        FaceLandmarker.FACE_LANDMARKS_RIGHT_EYE,
        { color: "#00FF00", lineWidth: 1 }
      );
      this._drawingUtils.drawConnectors(
        landmarks,
        FaceLandmarker.FACE_LANDMARKS_LEFT_EYE,
        { color: "#00FF00", lineWidth: 1 }
      );
      this._drawingUtils.drawConnectors(
        landmarks,
        FaceLandmarker.FACE_LANDMARKS_FACE_OVAL,
        { color: "#00AAFF", lineWidth: 1 }
      );
      this._drawingUtils.drawConnectors(
        landmarks,
        FaceLandmarker.FACE_LANDMARKS_LIPS,
        { color: "#FF5500", lineWidth: 1 }
      );
    }
  }
}
