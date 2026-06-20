// abi_probe.cpp
// Smoke test: can we link against OpenFace 2.2 official .lib (built May 2019, MSVC v141)
// using VS 2026 BuildTools (MSVC v143) without recompiling OpenFace?

#include <iostream>
#include <string>
#include <vector>

#include <opencv2/core/core.hpp>

// OpenFace public API
#include "FaceAnalyser.h"
#include "FaceAnalyserParameters.h"
#include "LandmarkDetectorParameters.h"

int main()
{
    std::cout << "=== OpenFace 2.2 ABI probe ===\n";
    std::cout << "Compiler: " << _MSC_VER << "\n";
    std::cout << "OpenCV  : " << CV_VERSION << "\n\n";

    // 1. Force linker to pull symbols from FaceAnalyser.lib
    FaceAnalysis::FaceAnalyserParameters fa_params;
    fa_params.OptimizeForVideos();
    std::cout << "[FA] params constructed, model_loc='"
              << fa_params.getModelLoc() << "', dynamic="
              << fa_params.getDynamic() << "\n";

    // 2. Force linker to pull symbols from LandmarkDetector.lib
    LandmarkDetector::FaceModelParameters det_params;
    std::cout << "[LD] params constructed, model_location='"
              << det_params.model_location << "'\n";

    // 3. Sanity: OpenCV Mat round-trip (link test for opencv_world410.lib)
    cv::Mat m(3, 3, CV_8UC3, cv::Scalar(0, 128, 255));
    std::cout << "[CV] Mat " << m.rows << "x" << m.cols
              << " channels=" << m.channels() << "\n";

    std::cout << "\n*** ABI PROBE PASSED ***\n";
    return 0;
}
