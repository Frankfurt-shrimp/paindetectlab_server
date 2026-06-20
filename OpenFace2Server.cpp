// OpenFace2Server.cpp
//
// Phase 2 v2 — supports both file-input (smoke test) and ZMQ socket loop.
//
// Usage:
//   OpenFace2Server.exe <of_bin_dir> --image <jpeg_path>     # one-shot file
//   OpenFace2Server.exe <of_bin_dir> --zmq <bind_addr>       # listen forever
//
//   <of_bin_dir>  Path to OpenFace_2.2.0_win_x64/  (chdir target so models
//                 resolve via their default relative paths)
//   --image <p>   Single-image inference mode (debug only)
//   --zmq <addr>  bind a ZeroMQ REP socket; per request: recv JPEG bytes,
//                 send back JSON. Example: tcp://127.0.0.1:5555
//
// ZMQ wire protocol (REP socket):
//   request  : raw JPEG bytes (single message frame)
//   response : UTF-8 JSON string (single message frame)
//
// JSON output schema (per request):
//   {
//     "face_found": bool,
//     "confidence": float,                 // 0.0–1.0
//     "bbox":       {x,y,w,h} or null,     // for downstream emotion crop
//     "au_intensity": {AU01:..., ..., AU45:...}  // 17 keys, 0.0–5.0
//     "au_presence":  {AU01:0/1, ..., AU45:0/1}  // 18 keys
//     "landmarks":  [[x,y]*68] or null,
//     "frame_w": int, "frame_h": int,
//     "latency_ms": int                    // server-side wall-clock
//   }

#include <chrono>
#include <cstdint>
#include <filesystem>
#include <iostream>
#include <string>
#include <vector>

#include <opencv2/core/core.hpp>
#include <opencv2/imgcodecs.hpp>
#include <opencv2/imgproc.hpp>

#include "FaceAnalyser.h"
#include "FaceAnalyserParameters.h"
#include "LandmarkDetectorFunc.h"
#include "LandmarkDetectorModel.h"
#include "LandmarkDetectorParameters.h"

#include "json.hpp"
#include "zmq.hpp"

using json = nlohmann::json;
namespace fs = std::filesystem;

// -----------------------------------------------------------------------------
// Helpers
// -----------------------------------------------------------------------------

struct Bbox {
    int x = 0, y = 0, w = 0, h = 0;
    bool valid = false;
};

// Compute a tight bbox from the 68 detected landmarks plus 10% padding,
// clamped to image bounds.
static Bbox bbox_from_landmarks(const cv::Mat_<float>& lm,
                                 int img_w, int img_h, float pad = 0.10f) {
    Bbox b;
    if (lm.rows < 2) return b;
    const int n = lm.rows / 2;  // 68
    float min_x = std::numeric_limits<float>::max();
    float min_y = min_x;
    float max_x = -min_x;
    float max_y = -min_x;
    for (int i = 0; i < n; ++i) {
        float x = lm.at<float>(i, 0);
        float y = lm.at<float>(i + n, 0);
        if (x < min_x) min_x = x;
        if (y < min_y) min_y = y;
        if (x > max_x) max_x = x;
        if (y > max_y) max_y = y;
    }
    float pad_x = (max_x - min_x) * pad;
    float pad_y = (max_y - min_y) * pad;
    int bx = std::max(0, (int)std::floor(min_x - pad_x));
    int by = std::max(0, (int)std::floor(min_y - pad_y));
    int bx2 = std::min(img_w - 1, (int)std::ceil(max_x + pad_x));
    int by2 = std::min(img_h - 1, (int)std::ceil(max_y + pad_y));
    b.x = bx;
    b.y = by;
    b.w = std::max(0, bx2 - bx);
    b.h = std::max(0, by2 - by);
    b.valid = (b.w > 0 && b.h > 0);
    return b;
}

static int64_t now_ms() {
    using namespace std::chrono;
    return duration_cast<milliseconds>(
        steady_clock::now().time_since_epoch()).count();
}

// -----------------------------------------------------------------------------
// OpenFace inference engine — load once, reuse forever
// -----------------------------------------------------------------------------

class OpenFaceEngine {
public:
    OpenFaceEngine() = default;

    bool load() {
        // Empty arguments → use OpenFace defaults. Models will be looked up
        // relative to current working directory, which we expect to be set
        // to the OF bin folder before this is called.
        std::vector<std::string> args = { "OpenFace2Server.exe" };

        det_params_ = std::make_unique<LandmarkDetector::FaceModelParameters>(args);
        face_model_ = std::make_unique<LandmarkDetector::CLNF>(det_params_->model_location);
        if (!face_model_->loaded_successfully) {
            std::cerr << "[FATAL] CLNF failed to load from "
                      << det_params_->model_location << "\n";
            return false;
        }

        FaceAnalysis::FaceAnalyserParameters fa_params(args);
        fa_params.OptimizeForVideos();   // online video mode (person normalization)
        face_analyser_ = std::make_unique<FaceAnalysis::FaceAnalyser>(fa_params);

        if (face_analyser_->GetAUClassNames().empty()) {
            std::cerr << "[WARN] FaceAnalyser loaded but has 0 AU classifiers\n";
        }

        au_intensity_names_ = face_analyser_->GetAURegNames();
        au_presence_names_  = face_analyser_->GetAUClassNames();
        return true;
    }

    // Process one frame; returns a JSON object with face_found, confidence,
    // bbox, landmarks (68 points), au_intensity, au_presence.
    json process(const cv::Mat& frame_bgr, double timestamp_seconds) {
        json out;
        const int64_t t0 = now_ms();

        if (frame_bgr.empty()) {
            out["face_found"] = false;
            out["error"] = "empty_image";
            out["latency_ms"] = 0;
            return out;
        }

        cv::Mat_<uchar> gray;
        cv::cvtColor(frame_bgr, gray, cv::COLOR_BGR2GRAY);

        bool detect_ok = LandmarkDetector::DetectLandmarksInVideo(
            frame_bgr, *face_model_, *det_params_, gray);

        face_analyser_->AddNextFrame(
            frame_bgr,
            face_model_->detected_landmarks,
            face_model_->detection_success,
            timestamp_seconds,
            /*online=*/true);

        out["face_found"] = (bool)face_model_->detection_success;
        out["confidence"] = (double)face_model_->detection_certainty;

        Bbox b = bbox_from_landmarks(face_model_->detected_landmarks,
                                      frame_bgr.cols, frame_bgr.rows);
        if (b.valid && face_model_->detection_success) {
            out["bbox"] = { {"x", b.x}, {"y", b.y}, {"w", b.w}, {"h", b.h} };
        } else {
            out["bbox"] = nullptr;
        }

        json au_int_obj = json::object();
        json au_pre_obj = json::object();
        for (const auto& [name, value] : face_analyser_->GetCurrentAUsReg()) {
            au_int_obj[name] = value;
        }
        for (const auto& [name, value] : face_analyser_->GetCurrentAUsClass()) {
            au_pre_obj[name] = (int)value;
        }
        out["au_intensity"] = au_int_obj;
        out["au_presence"]  = au_pre_obj;

        // Optional: 68 landmarks (useful for frontend overlay)
        const auto& lm = face_model_->detected_landmarks;
        if (face_model_->detection_success && lm.rows >= 2) {
            json arr = json::array();
            const int n = lm.rows / 2;
            for (int i = 0; i < n; ++i) {
                arr.push_back({ lm.at<float>(i, 0), lm.at<float>(i + n, 0) });
            }
            out["landmarks"] = arr;
        } else {
            out["landmarks"] = nullptr;
        }

        out["latency_ms"] = (int)(now_ms() - t0);
        out["frame_w"] = frame_bgr.cols;
        out["frame_h"] = frame_bgr.rows;
        (void)detect_ok;
        return out;
    }

    // Reset temporal state (call at session boundaries)
    void reset() {
        if (face_model_)    face_model_->Reset();
        if (face_analyser_) face_analyser_->Reset();
    }

    const std::vector<std::string>& au_intensity_names() const { return au_intensity_names_; }
    const std::vector<std::string>& au_presence_names()  const { return au_presence_names_; }

private:
    std::unique_ptr<LandmarkDetector::FaceModelParameters> det_params_;
    std::unique_ptr<LandmarkDetector::CLNF>                face_model_;
    std::unique_ptr<FaceAnalysis::FaceAnalyser>            face_analyser_;
    std::vector<std::string> au_intensity_names_;
    std::vector<std::string> au_presence_names_;
};

// -----------------------------------------------------------------------------
// CLI parsing (minimal)
// -----------------------------------------------------------------------------

struct CliArgs {
    std::string of_bin_dir;
    std::string image_path;
    std::string zmq_bind;
    bool ok = false;
    std::string err;
};

static CliArgs parse_args(int argc, char** argv) {
    CliArgs c;
    if (argc < 4) {
        c.err = "usage: OpenFace2Server.exe <of_bin_dir> (--image <jpeg> | --zmq <bind_addr>)";
        return c;
    }
    c.of_bin_dir = argv[1];
    for (int i = 2; i < argc; ++i) {
        std::string a = argv[i];
        if (a == "--image" && i + 1 < argc) {
            c.image_path = argv[++i];
        } else if (a == "--zmq" && i + 1 < argc) {
            c.zmq_bind = argv[++i];
        } else {
            c.err = "unknown flag: " + a;
            return c;
        }
    }
    if (c.image_path.empty() && c.zmq_bind.empty()) {
        c.err = "either --image or --zmq required";
        return c;
    }
    if (!c.image_path.empty() && !c.zmq_bind.empty()) {
        c.err = "--image and --zmq are mutually exclusive";
        return c;
    }
    c.ok = true;
    return c;
}

// -----------------------------------------------------------------------------
// ZMQ REP loop
// -----------------------------------------------------------------------------

static int run_zmq_loop(OpenFaceEngine& engine, const std::string& bind_addr) {
    try {
        zmq::context_t ctx(1);
        zmq::socket_t sock(ctx, zmq::socket_type::rep);
        sock.set(zmq::sockopt::linger, 0);
        sock.bind(bind_addr);
        std::cerr << "[INFO] ZMQ REP listening on " << bind_addr << "\n";
        std::cerr << "[INFO] ready (send a JPEG, get a JSON)\n";

        uint64_t frame_count = 0;
        const auto t_start = std::chrono::steady_clock::now();

        while (true) {
            zmq::message_t request;
            auto recv_result = sock.recv(request, zmq::recv_flags::none);
            if (!recv_result) continue;

            json result;

            if (request.size() < 4) {
                result["face_found"] = false;
                result["error"] = "payload_too_small";
            } else {
                cv::Mat raw(1, (int)request.size(), CV_8UC1,
                            const_cast<void*>(request.data()));
                cv::Mat img = cv::imdecode(raw, cv::IMREAD_COLOR);
                if (img.empty()) {
                    result["face_found"] = false;
                    result["error"] = "imdecode_failed";
                } else {
                    double ts =
                        std::chrono::duration<double>(
                            std::chrono::steady_clock::now() - t_start).count();
                    result = engine.process(img, ts);
                }
            }

            result["frame_seq"] = frame_count++;

            std::string s = result.dump();
            zmq::message_t reply(s.size());
            std::memcpy(reply.data(), s.data(), s.size());
            sock.send(std::move(reply), zmq::send_flags::none);

            if ((frame_count % 100) == 0) {
                auto elapsed_s = std::chrono::duration<double>(
                    std::chrono::steady_clock::now() - t_start).count();
                std::cerr << "[STAT] frames=" << frame_count
                          << " elapsed=" << elapsed_s << "s"
                          << " avg_fps=" << (frame_count / elapsed_s) << "\n";
            }
        }
    } catch (const zmq::error_t& e) {
        std::cerr << "[FATAL] zmq error: " << e.what() << "\n";
        return 10;
    } catch (const std::exception& e) {
        std::cerr << "[FATAL] " << e.what() << "\n";
        return 11;
    }
    return 0;
}

// -----------------------------------------------------------------------------
// main
// -----------------------------------------------------------------------------

int main(int argc, char** argv) {
    auto args = parse_args(argc, argv);
    if (!args.ok) {
        std::cerr << "[ERROR] " << args.err << "\n";
        return 2;
    }

    // chdir to OpenFace bin so all relative model paths resolve.
    std::error_code ec;
    fs::current_path(args.of_bin_dir, ec);
    if (ec) {
        std::cerr << "[FATAL] chdir to " << args.of_bin_dir
                  << " failed: " << ec.message() << "\n";
        return 3;
    }
    std::cerr << "[INFO] cwd = " << fs::current_path().string() << "\n";

    OpenFaceEngine engine;
    const int64_t t_load = now_ms();
    if (!engine.load()) {
        std::cerr << "[FATAL] engine.load() failed\n";
        return 4;
    }
    std::cerr << "[INFO] models loaded in " << (now_ms() - t_load) << " ms\n";
    std::cerr << "[INFO] AU intensity outputs (" << engine.au_intensity_names().size() << "): ";
    for (const auto& n : engine.au_intensity_names()) std::cerr << n << " ";
    std::cerr << "\n[INFO] AU presence outputs ("   << engine.au_presence_names().size() << "): ";
    for (const auto& n : engine.au_presence_names())  std::cerr << n << " ";
    std::cerr << "\n";

    if (!args.zmq_bind.empty()) {
        return run_zmq_loop(engine, args.zmq_bind);
    }

    // --image mode
    cv::Mat img = cv::imread(args.image_path, cv::IMREAD_COLOR);
    if (img.empty()) {
        std::cerr << "[FATAL] cv::imread failed for " << args.image_path << "\n";
        return 5;
    }
    std::cerr << "[INFO] loaded image " << img.cols << "x" << img.rows << "\n";

    json result = engine.process(img, /*timestamp_seconds=*/0.0);
    std::cout << result.dump(2) << "\n";
    return 0;
}
