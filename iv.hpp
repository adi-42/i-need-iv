#pragma once

#include "bsm.hpp"

#include <string>

struct ImpliedVolatilityResult {
    std::string status;
    double volatility = 0.0;
    double modelPrice = 0.0;
    double vega = 0.0;
    double residual = 0.0;
    int iterations = 0;
};

Contract forwardOptionPrice(double forward, double strike, double rate, double volatility, double maturity, bool call);
ImpliedVolatilityResult solveImpliedVolatility(
    double forward, double strike, double rate, double maturity, double marketPrice, bool call);
