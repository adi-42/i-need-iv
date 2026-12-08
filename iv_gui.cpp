#include "iv.hpp"

#include <iomanip>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

int main(int argc, char* argv[]) {
    try {
        const bool priceMode = argc == 2 && std::string(argv[1]) == "--price";
        if (argc != 1 && !priceMode) {
            throw std::invalid_argument("Usage: iv_gui.exe [--price]; stdin rows: forward strike years rate price_or_volatility call|put");
        }
        std::vector<ImpliedVolatilityResult> results;
        std::string line;
        while (std::getline(std::cin, line)) {
            if (line.empty() || results.size() >= 10000) {
                throw std::invalid_argument("Use 1 to 10000 nonempty quote rows.");
            }
            std::istringstream row(line);
            double forward, strike, maturity, rate, input;
            std::string option, extra;
            if (!(row >> forward >> strike >> maturity >> rate >> input >> option) ||
                (row >> extra) || (option != "call" && option != "put")) {
                throw std::invalid_argument("Invalid IV batch row.");
            }
            if (priceMode) {
                const Contract value = forwardOptionPrice(forward, strike, rate, input, maturity, option == "call");
                results.push_back({"ok", input, value.premium, value.vega, 0.0, 0});
            } else {
                results.push_back(solveImpliedVolatility(forward, strike, rate, maturity, input, option == "call"));
            }
        }
        if (results.empty()) {
            throw std::invalid_argument("At least one quote is required.");
        }
        std::cout << std::setprecision(17) << '[';
        for (std::size_t index = 0; index < results.size(); ++index) {
            if (index != 0) {
                std::cout << ',';
            }
            const auto& result = results[index];
            std::cout << "{\"status\":\"" << result.status << "\",\"iv\":";
            if (result.status == "ok") {
                std::cout << result.volatility;
            } else {
                std::cout << "null";
            }
            std::cout << ",\"model_price\":" << result.modelPrice << ",\"vega\":" << result.vega
                      << ",\"residual\":" << result.residual << ",\"iterations\":" << result.iterations << '}';
        }
        std::cout << "]\n";
    } catch (const std::exception& error) {
        std::cerr << "IV calculation failed: " << error.what() << '\n';
        return 1;
    }
}
