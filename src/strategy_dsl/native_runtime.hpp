#pragma once
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>
#include <algorithm>
#include <charconv>
#include <iomanip>
#include <limits>
#include <locale>
#include <sstream>
#include <cstring>
#include "strategy.h"

namespace sd {
using V = sd_value;
inline V invalid() { return {0.0, 0}; }
inline V number(double x) { return std::isfinite(x) ? V{x, 1} : invalid(); }
inline V boolean(bool x) { return {x ? 1.0 : 0.0, 1}; }
inline V choose(V c, V yes, V no) { return c.valid ? (c.value != 0 ? yes : no) : invalid(); }
struct Pair { V a, b; };
struct State {
    uint64_t session = 0;
    int64_t time = -1;
    std::unordered_map<size_t, std::deque<Pair>> histories;
    std::unordered_map<size_t, uint64_t> cooldowns;
};
inline V lag(std::deque<Pair>& h, V x, size_t periods) {
    V result = h.size() == periods ? h.front().a : invalid();
    h.push_back({x, invalid()});
    if (h.size() > periods) h.pop_front();
    return result;
}
inline V rolling(std::deque<Pair>& h, V x, size_t window, size_t min_valid, bool mean) {
    h.push_back({x, invalid()});
    if (h.size() > window) h.pop_front();
    double sum = 0.0;
    size_t count = 0;
    for (const auto& p : h) if (p.a.valid) { sum += p.a.value; ++count; }
    return count >= min_valid ? number(mean ? sum / count : sum) : invalid();
}
inline V crossing(std::deque<Pair>& h, V a, V b) {
    V result = invalid();
    if (!h.empty() && h.front().a.valid && h.front().b.valid && a.valid && b.valid)
        result = boolean(h.front().a.value <= h.front().b.value && a.value > b.value);
    h.clear();
    h.push_back({a, b});
    return result;
}
inline V cooldown(uint64_t& remaining, V x, uint64_t periods) {
    V result = x.valid ? boolean(x.value != 0 && remaining == 0) : invalid();
    if (result.valid && result.value != 0) remaining = periods;
    else if (remaining) --remaining;
    return result;
}
struct Engine {
    std::unordered_map<uint64_t, State> symbols;
    int64_t seq = -1, available = -1;
    std::string error;
};
template <class T> T read_integer(std::istream& input) {
    std::string token;
    if (!(input >> token)) throw std::invalid_argument("Truncated snapshot");
    T value;
    auto result = std::from_chars(token.data(), token.data() + token.size(), value);
    if (result.ec != std::errc() || result.ptr != token.data() + token.size())
        throw std::invalid_argument("Invalid snapshot integer");
    return value;
}
inline V read_value(std::istream& input, bool is_bool) {
    auto valid = read_integer<unsigned>(input);
    uint64_t bits = read_integer<uint64_t>(input);
    double value;
    static_assert(sizeof(double) == sizeof(uint64_t) && std::numeric_limits<double>::is_iec559,
                  "Snapshot requires IEEE-754 binary64");
    std::memcpy(&value, &bits, sizeof(value));
    if (valid > 1 || !std::isfinite(value) ||
        (!valid && value != 0.0) || (valid && is_bool && value != 0.0 && value != 1.0))
        throw std::invalid_argument("Invalid snapshot value");
    return {value, static_cast<uint8_t>(valid)};
}
inline void write_value(std::ostream& output, V value) {
    uint64_t bits = 0;
    if (value.valid) std::memcpy(&bits, &value.value, sizeof(bits));
    output << unsigned(value.valid) << ' ' << bits << ' ';
}
} // namespace sd
