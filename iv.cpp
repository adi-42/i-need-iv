#include "iv.hpp"

#include <algorithm>
#include <cmath>
#include <stdexcept>

Contract forwardOptionPrice(double forward, double strike, double rate, double volatility, double maturity, bool call) {
    if (!std::isfinite(forward) || !std::isfinite(strike) || !std::isfinite(rate) ||
        !std::isfinite(volatility) || !std::isfinite(maturity) ||
        forward <= 0.0 || strike <= 0.0 || maturity <= 0.0 ||
        maturity > 30.0 || std::abs(rate) > 0.5 || volatility < 0.0 || volatility > 5.0) {
        throw std::invalid_argument("Forward pricing requires positive forward/strike/maturity and bounded finite inputs.");
    }
    // A prepaid forward is the zero-dividend spot input to the existing BSM engine.
    return blackScholesOptionPricing(forward * std::exp(-rate * maturity), strike, rate, volatility, maturity, call);
}

ImpliedVolatilityResult solveImpliedVolatility(
    double forward, double strike, double rate, double maturity, double marketPrice, bool call) {
    forwardOptionPrice(forward, strike, rate, 0.0, maturity, call);
    if (!std::isfinite(marketPrice) || marketPrice < 0.0) {
        throw std::invalid_argument("Observed option price must be finite and nonnegative.");
    }
    const double discount = std::exp(-rate * maturity);
    const double lower = discount * std::max(call ? forward - strike : strike - forward, 0.0);
    const double upper = discount * (call ? forward : strike);
    const double tolerance = std::max(1e-8, 1e-10 * marketPrice);
    if (marketPrice < lower - tolerance || marketPrice > upper + tolerance) {
        return {"outside_price_bounds"};
    }
    if (marketPrice <= lower + tolerance) {
        return {"no_time_value"};
    }
    if (marketPrice >= upper - tolerance) {
        return {"at_upper_bound"};
    }
    double low = 0.0;
    double high = 0.5;
    while (high < 5.0 && forwardOptionPrice(forward, strike, rate, high, maturity, call).premium < marketPrice) {
        high = std::min(5.0, high * 2.0);
    }
    if (forwardOptionPrice(forward, strike, rate, high, maturity, call).premium < marketPrice - tolerance) {
        return {"above_500_percent_bracket"};
    }
    double volatility = std::min(0.2, high * 0.5);
    for (int iteration = 1; iteration <= 100; ++iteration) {
        const Contract value = forwardOptionPrice(forward, strike, rate, volatility, maturity, call);
        const double error = value.premium - marketPrice;
        if (std::abs(error) <= tolerance) {
            return {"ok", volatility, value.premium, value.vega, error, iteration};
        }
        if (error > 0.0) {
            high = volatility;
        } else {
            low = volatility;
        }
        const double candidate = value.vega > 1e-12 ? volatility - error / value.vega : -1.0;
        volatility = std::isfinite(candidate) && candidate > low && candidate < high
            ? candidate : 0.5 * (low + high);
    }
    return {"no_convergence"};
}
