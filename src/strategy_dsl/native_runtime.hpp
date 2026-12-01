#pragma once
// Runtime shared by generated strategies. Nothing here allocates after a
// symbol's State is constructed, so a step cannot fail half way through.
#include <algorithm>
#include <charconv>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <iomanip>
#include <limits>
#include <locale>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>
#include "strategy.h"

namespace sd {
static_assert(sizeof(double) == sizeof(uint64_t) && std::numeric_limits<double>::is_iec559,
              "Requires IEEE-754 binary64");
using V = sd_value;
using u128 = unsigned __int128;
inline V invalid() { return {0.0, 0}; }
inline V number(double x) { return std::isfinite(x) ? V{x, 1} : invalid(); }
inline V boolean(bool x) { return {x ? 1.0 : 0.0, 1}; }
inline V choose(V c, V yes, V no) { return c.valid ? (c.value != 0 ? yes : no) : invalid(); }

// ------------------------------------------------------------ exact sums
// A finite double is m * 2^e with integer m < 2^53 and e >= -1074, so a sum of
// doubles is an integer in units of 2^-1074 (squares: 2^-2148). Fixed holds it
// in two's complement; adding and evicting are exact. Widths cover 10^6 values
// of DBL_MAX: 2^(53+2045+20) for sums, 2^(106+4090+20) for squares.
template <size_t N> struct Fixed {
    uint64_t w[N] = {};
    void add(u128 magnitude, size_t shift, bool subtract) {
        size_t k = shift / 64, b = shift % 64;
        uint64_t lo = static_cast<uint64_t>(magnitude), hi = static_cast<uint64_t>(magnitude >> 64);
        uint64_t part[3] = {lo << b, b ? (hi << b) | (lo >> (64 - b)) : hi, b ? hi >> (64 - b) : 0};
        uint64_t carry = 0;
        for (size_t j = k; j < N && (j < k + 3 || carry); ++j) {
            uint64_t p = j < k + 3 ? part[j - k] : 0;
            if (!subtract) {
                u128 s = static_cast<u128>(w[j]) + p + carry;
                w[j] = static_cast<uint64_t>(s);
                carry = static_cast<uint64_t>(s >> 64);
            } else {
                u128 d = static_cast<u128>(w[j]) - p - carry;
                w[j] = static_cast<uint64_t>(d);
                carry = (d >> 64) ? 1 : 0;
            }
        }
    }
    bool negative() const { return w[N - 1] >> 63; }
};
constexpr size_t SUM_LIMBS = 34, SQUARE_LIMBS = 67;

inline bool split(double x, uint64_t& m, int& e) {
    uint64_t bits;
    std::memcpy(&bits, &x, sizeof bits);
    uint64_t exponent = (bits >> 52) & 0x7ff, fraction = bits & ((uint64_t(1) << 52) - 1);
    m = exponent ? fraction | (uint64_t(1) << 52) : fraction;
    e = exponent ? static_cast<int>(exponent) - 1075 : -1074;
    return bits >> 63;
}

// Unsigned magnitude for the read path. Products of two sums need 68 limbs.
constexpr size_t MAG = 80;
struct Mag {
    uint64_t w[MAG] = {};
    size_t n = 0;
    void trim() { while (n && !w[n - 1]) --n; }
    size_t bits() const { return n ? 64 * (n - 1) + 64 - __builtin_clzll(w[n - 1]) : 0; }
    bool bit(size_t i) const { return i / 64 < n && ((w[i / 64] >> (i % 64)) & 1); }
    bool any_below(size_t i) const {
        for (size_t j = 0; j < i / 64 && j < n; ++j) if (w[j]) return true;
        return i % 64 && i / 64 < n && (w[i / 64] & ((uint64_t(1) << (i % 64)) - 1));
    }
    uint64_t extract(size_t from, size_t count) const {  // count <= 64
        uint64_t result = 0;
        for (size_t i = 0; i < count; ++i) result |= uint64_t(bit(from + i)) << i;
        return result;
    }
};
template <size_t N> Mag magnitude(const Fixed<N>& x, bool& negative) {
    static_assert(N <= MAG, "Mag too small");
    Mag m;
    negative = x.negative();
    uint64_t carry = 1;
    for (size_t j = 0; j < N; ++j) {
        uint64_t v = negative ? ~x.w[j] : x.w[j];
        if (negative) { u128 s = static_cast<u128>(v) + carry; v = static_cast<uint64_t>(s); carry = s >> 64; }
        m.w[j] = v;
    }
    m.n = N;
    m.trim();
    return m;
}
// Operand widths are bounded by SUM_LIMBS/SQUARE_LIMBS, so products fit in MAG;
// these run inside the noexcept step and must not throw.
inline Mag multiply(const Mag& a, const Mag& b) {
    static_assert(2 * SUM_LIMBS <= MAG && SQUARE_LIMBS + 1 <= MAG, "Mag too small");
    Mag r;
    for (size_t i = 0; i < a.n; ++i) {
        uint64_t carry = 0;
        for (size_t j = 0; j < b.n; ++j) {
            u128 t = static_cast<u128>(a.w[i]) * b.w[j] + r.w[i + j] + carry;
            r.w[i + j] = static_cast<uint64_t>(t);
            carry = static_cast<uint64_t>(t >> 64);
        }
        r.w[i + b.n] = carry;
    }
    r.n = a.n + b.n;
    r.trim();
    return r;
}
inline Mag multiply(const Mag& a, uint64_t b) {
    Mag small;
    small.w[0] = b;
    small.n = b ? 1 : 0;
    return multiply(a, small);
}
inline Mag subtract(const Mag& a, const Mag& b) {  // requires a >= b
    Mag r;
    uint64_t borrow = 0;
    for (size_t j = 0; j < a.n; ++j) {
        u128 d = static_cast<u128>(a.w[j]) - (j < b.n ? b.w[j] : 0) - borrow;
        r.w[j] = static_cast<uint64_t>(d);
        borrow = (d >> 64) ? 1 : 0;
    }
    r.n = a.n;
    r.trim();
    return r;
}
inline Mag shift_left(const Mag& a, size_t s) {
    Mag r;
    size_t k = s / 64, b = s % 64;
    for (size_t j = 0; j < a.n; ++j) {
        r.w[j + k] |= a.w[j] << b;
        if (b) r.w[j + k + 1] |= a.w[j] >> (64 - b);
    }
    r.n = a.n + k + 1;
    r.trim();
    return r;
}
inline Mag divide(const Mag& a, uint64_t d, uint64_t& remainder) {
    Mag q;
    u128 r = 0;
    for (size_t j = a.n; j-- > 0;) {
        r = (r << 64) | a.w[j];
        q.w[j] = static_cast<uint64_t>(r / d);
        r %= d;
    }
    q.n = a.n;
    q.trim();
    remainder = static_cast<uint64_t>(r);
    return q;
}
// (-1)^negative * a / d * 2^-scale, rounded once to nearest-even. Matches
// CPython's int / int, which the reference interpreter uses.
inline V rounded(Mag a, bool negative, uint64_t d, size_t scale) {
    if (!a.n) return number(0.0);
    long bl = static_cast<long>(a.bits()), dl = 64 - __builtin_clzll(d);
    long lift = std::max(0L, dl + 56 - bl);  // quotient keeps >= 55 bits
    uint64_t remainder;
    Mag q = divide(shift_left(a, static_cast<size_t>(lift)), d, remainder);
    long e = -static_cast<long>(scale) - lift;
    long qb = static_cast<long>(q.bits());
    long drop = std::max(qb - 53, -1074 - e);  // keep 53 bits, or stop at 2^-1074
    uint64_t kept = 0;
    bool half = false, sticky = remainder != 0;
    if (drop <= qb) {
        kept = q.extract(static_cast<size_t>(drop), static_cast<size_t>(qb - drop));
        half = q.bit(static_cast<size_t>(drop - 1));
        sticky = sticky || q.any_below(static_cast<size_t>(drop - 1));
    }
    if (half && (sticky || (kept & 1))) ++kept;
    double result = std::ldexp(static_cast<double>(kept), static_cast<int>(e + drop));
    return number(negative ? -result : result);
}

// ------------------------------------------------------------ state kinds
struct Ring {  // most recent `capacity` values of one node
    std::vector<V> buffer;
    size_t capacity, start = 0, size = 0;
    explicit Ring(size_t c) : buffer(c), capacity(c) {}
    void push(V v) {
        if (size < capacity) buffer[(start + size++) % capacity] = v;
        else { buffer[start] = v; start = (start + 1) % capacity; }
    }
    V back(size_t k) const { return buffer[(start + size - 1 - k) % capacity]; }
};
inline bool before(double a, double b) {  // total order with -0.0 < +0.0
    return a < b || (a == b && std::signbit(a) && !std::signbit(b));
}
struct Monotone {  // deque of (index, value); preallocated, never grows
    std::vector<std::pair<uint64_t, double>> buffer;
    size_t head = 0, size = 0;
    explicit Monotone(size_t c) : buffer(c) {}
    std::pair<uint64_t, double>& at(size_t i) { return buffer[(head + i) % buffer.size()]; }
    void push(uint64_t index, double x, size_t length, bool low) {
        while (size && at(0).first + length <= index) { head = (head + 1) % buffer.size(); --size; }
        while (size && !(low ? before(at(size - 1).second, x) : before(x, at(size - 1).second))) --size;
        at(size++) = {index, x};
    }
    void expire(uint64_t index, size_t length) {
        while (size && at(0).first + length <= index) { head = (head + 1) % buffer.size(); --size; }
    }
};
struct Window {  // statistics of the last `length` values of one node
    size_t length;
    bool sums, squares;
    uint64_t count = 0, index = 0;
    Fixed<SUM_LIMBS> total;
    Fixed<SQUARE_LIMBS> square_total;
    std::unique_ptr<Monotone> low, high;
    Window(size_t n, bool s, bool q, bool l, bool h) : length(n), sums(s || q), squares(q) {
        if (l) low = std::make_unique<Monotone>(n);
        if (h) high = std::make_unique<Monotone>(n);
    }
    void apply(V x, bool remove) {
        if (!x.valid) return;
        remove ? --count : ++count;
        if (!sums || x.value == 0.0) return;
        uint64_t m;
        int e;
        bool negative = split(x.value, m, e);
        total.add(m, static_cast<size_t>(e + 1074), negative != remove);
        if (squares) square_total.add(static_cast<u128>(m) * m, static_cast<size_t>(2 * e + 2148), remove);
    }
    void add(V x) {
        apply(x, false);
        ++index;
        for (auto* q : {low.get(), high.get()}) {
            if (!q) continue;
            if (x.valid) q->push(index, x.value, length, q == low.get());
            else q->expire(index, length);
        }
    }
    // Read the leaving value before ring.push; the ring may be exactly `length` long.
    bool full(const Ring& ring) const { return ring.size >= length; }
    V leaving(const Ring& ring) const { return full(ring) ? ring.back(length - 1) : invalid(); }
    void update(bool evict, V old, V x) {
        if (evict) apply(old, true);
        add(x);
    }
    void reset() {
        count = index = 0;
        total = {};
        square_total = {};
        if (low) low->head = low->size = 0;
        if (high) high->head = high->size = 0;
    }
    void rebuild(const Ring& ring) {
        for (size_t k = std::min(ring.size, length); k-- > 0;) add(ring.back(k));
    }
    V sum() const { bool n; return rounded(magnitude(total, n), n, 1, 1074); }
    V mean() const { bool n; return rounded(magnitude(total, n), n, count, 1074); }
    V variance(uint64_t ddof) const {
        if (count <= ddof) return invalid();
        bool unused;
        Mag s = magnitude(total, unused), q = magnitude(square_total, unused);
        // n*sum(x^2) - (sum x)^2 is exact and nonnegative.
        return rounded(subtract(multiply(q, count), multiply(s, s)), false, count * (count - ddof), 2148);
    }
    V minimum() { return number(low->at(0).second); }
    V maximum() { return number(high->at(0).second); }
};
inline V cooldown(uint64_t& remaining, V x, uint64_t periods) {
    V result = x.valid ? boolean(x.value != 0 && remaining == 0) : invalid();
    if (result.valid && result.value != 0) remaining = periods;
    else if (remaining) --remaining;
    return result;
}
struct Ewm {
    uint64_t count = 0;
    double mean = 0.0, weight = 0.0;
    // An update that overflows is reported as invalid and leaves the state unchanged.
    V step(V x, double alpha, bool adjust, uint64_t min_valid) {
        if (x.valid) {
            double next_mean = x.value, next_weight = 1.0;
            if (count) {
                double w = alpha;
                next_weight = weight;
                if (adjust) { next_weight = (1.0 - alpha) * weight + 1.0; w = 1.0 / next_weight; }
                next_mean = (1.0 - w) * mean + w * x.value;
            }
            if (!std::isfinite(next_mean) || !std::isfinite(next_weight)) return invalid();
            mean = next_mean;
            weight = next_weight;
            ++count;
        }
        return count >= min_valid ? number(mean) : invalid();
    }
};

// ------------------------------------------------------------ snapshots
template <class T> T read_integer(std::istream& input) {
    std::string token;
    if (!(input >> token)) throw std::invalid_argument("Truncated snapshot");
    T value;
    auto result = std::from_chars(token.data(), token.data() + token.size(), value);
    if (result.ec != std::errc() || result.ptr != token.data() + token.size())
        throw std::invalid_argument("Invalid snapshot integer");
    return value;
}
inline double read_double(std::istream& input) {
    uint64_t bits = read_integer<uint64_t>(input);
    double value;
    std::memcpy(&value, &bits, sizeof value);
    return value;
}
inline V read_value(std::istream& input, bool is_bool) {
    auto valid = read_integer<unsigned>(input);
    double value = read_double(input);
    if (valid > 1 || !std::isfinite(value) ||
        (!valid && value != 0.0) || (valid && is_bool && value != 0.0 && value != 1.0))
        throw std::invalid_argument("Invalid snapshot value");
    return {value, static_cast<uint8_t>(valid)};
}
inline void write_double(std::ostream& output, double value) {
    uint64_t bits;
    std::memcpy(&bits, &value, sizeof bits);
    output << bits << ' ';
}
inline void write_value(std::ostream& output, V value) {
    output << unsigned(value.valid) << ' ';
    write_double(output, value.valid ? value.value : 0.0);
}
inline void write_ring(std::ostream& output, size_t node, const Ring& ring) {
    output << node << ' ' << ring.size << ' ';
    for (size_t k = ring.size; k-- > 0;) write_value(output, ring.back(k));
    output << '\n';
}
inline void read_ring(std::istream& input, size_t node, Ring& ring, bool is_bool) {
    if (read_integer<size_t>(input) != node) throw std::invalid_argument("Snapshot node mismatch");
    size_t count = read_integer<size_t>(input);
    if (count < 1 || count > ring.capacity) throw std::invalid_argument("Snapshot history length invalid");
    for (size_t j = 0; j < count; ++j) ring.push(read_value(input, is_bool));
}
// All rings saw the same events: each holds min(capacity, N) values for one N.
inline void check_rings(const std::vector<const Ring*>& rings) {
    size_t partial = std::numeric_limits<size_t>::max();
    for (auto* r : rings) if (r->size < r->capacity) partial = std::min(partial, r->size);
    for (auto* r : rings)
        if (r->size != std::min(r->capacity, partial)) throw std::invalid_argument("Snapshot histories disagree");
}
inline void write_ewm(std::ostream& output, size_t node, const Ewm& e) {
    output << node << ' ' << e.count << ' ';
    write_double(output, e.mean);
    write_double(output, e.weight);
    output << '\n';
}
inline void read_ewm(std::istream& input, size_t node, Ewm& e) {
    if (read_integer<size_t>(input) != node) throw std::invalid_argument("Snapshot node mismatch");
    e.count = read_integer<uint64_t>(input);
    e.mean = read_double(input);
    e.weight = read_double(input);
    bool empty = e.count == 0;
    if (empty ? (e.mean != 0.0 || std::signbit(e.mean) || e.weight != 0.0)
              : (!std::isfinite(e.mean) || !std::isfinite(e.weight) || e.weight < 1.0))
        throw std::invalid_argument("Invalid snapshot ewm state");
}
}  // namespace sd
