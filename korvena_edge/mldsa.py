"""ML-DSA-65 signature verification (NIST FIPS 204), plain Python, no packages.

Licences carry a post-quantum signature next to the RSA one, so they stay trustworthy when
large quantum computers can forge RSA. Only verification lives here; Korvena signs on the server.
Pure ML-DSA with a context string (empty by default), as OpenSSL and Node sign it.
"""
import hashlib
import hmac

Q = 8380417
N = 256
D = 13
K, L, ETA, TAU, BETA, GAMMA1, GAMMA2, OMEGA, LAMBDA = 6, 5, 4, 49, 196, 1 << 19, (Q - 1) // 32, 55, 192
PK_BYTES = 32 + K * 320
SIG_BYTES = LAMBDA // 4 + L * 640 + OMEGA + K


def _brv8(m):
    return int(f"{m:08b}"[::-1], 2)


ZETAS = [pow(1753, _brv8(m), Q) for m in range(256)]
INV_N = pow(256, -1, Q)


def _shake256(data, n):
    return hashlib.shake_256(data).digest(n)


def _unpack(data, bits, count):
    """count little-endian bit fields of `bits` bits each (FIPS 204 bit order: least significant bit first)."""
    x, mask = int.from_bytes(data, "little"), (1 << bits) - 1
    return [(x >> (bits * i)) & mask for i in range(count)]


def _pack(coeffs, bits):
    x = 0
    for i, c in enumerate(coeffs):
        x |= c << (bits * i)
    return x.to_bytes(len(coeffs) * bits // 8, "little")


def ntt(w):
    w, m, ln = list(w), 0, 128
    while ln >= 1:
        for start in range(0, N, 2 * ln):
            m += 1
            z = ZETAS[m]
            for j in range(start, start + ln):
                t = z * w[j + ln] % Q
                w[j + ln] = (w[j] - t) % Q
                w[j] = (w[j] + t) % Q
        ln //= 2
    return w


def intt(w):
    w, m, ln = list(w), 256, 1
    while ln < N:
        for start in range(0, N, 2 * ln):
            m -= 1
            z = Q - ZETAS[m]
            for j in range(start, start + ln):
                t = w[j]
                w[j] = (t + w[j + ln]) % Q
                w[j + ln] = z * (t - w[j + ln]) % Q
        ln *= 2
    return [x * INV_N % Q for x in w]


def _rej_ntt_poly(seed):
    out, n = [], 1024
    while True:
        buf = hashlib.shake_128(seed).digest(n)
        out, i = [], 0
        while len(out) < N and i + 3 <= len(buf):
            z = buf[i] | buf[i + 1] << 8 | (buf[i + 2] & 0x7F) << 16
            if z < Q:
                out.append(z)
            i += 3
        if len(out) == N:
            return out
        n *= 2


def _expand_a(rho):
    return [[_rej_ntt_poly(rho + bytes([s, r])) for s in range(L)] for r in range(K)]


def _sample_in_ball(seed):
    c = [0] * N
    buf, n = _shake256(seed, 8 + 256), 8 + 256
    signs, pos = int.from_bytes(buf[:8], "little"), 8
    for i in range(N - TAU, N):
        while True:
            if pos >= n:
                n *= 2
                buf = _shake256(seed, n)
            j = buf[pos]
            pos += 1
            if j <= i:
                break
        c[i] = c[j]
        c[j] = Q - 1 if (signs >> (i + TAU - N)) & 1 else 1
    return c


def _decompose(r):
    r = r % Q
    r0 = r % (2 * GAMMA2)
    if r0 > GAMMA2:
        r0 -= 2 * GAMMA2
    if r - r0 == Q - 1:
        return 0, r0 - 1
    return (r - r0) // (2 * GAMMA2), r0


def _use_hint(h, r):
    m = (Q - 1) // (2 * GAMMA2)
    r1, r0 = _decompose(r)
    if h:
        return (r1 + 1) % m if r0 > 0 else (r1 - 1) % m
    return r1


def _hint_unpack(y):
    h, index = [[0] * N for _ in range(K)], 0
    for i in range(K):
        end = y[OMEGA + i]
        if end < index or end > OMEGA:
            return None
        first = index
        while index < end:
            if index > first and y[index - 1] >= y[index]:
                return None
            h[i][y[index]] = 1
            index += 1
    if any(y[i] for i in range(index, OMEGA)):
        return None
    return h


def verify(pk, msg, sig, ctx=b""):
    """True when sig is a valid ML-DSA-65 signature of msg under public key pk (raw bytes)."""
    if len(pk) != PK_BYTES or len(sig) != SIG_BYTES or len(ctx) > 255:
        return False
    rho, t1 = pk[:32], [_unpack(pk[32 + 320 * i:32 + 320 * (i + 1)], 10, N) for i in range(K)]
    ct, off = sig[:LAMBDA // 4], LAMBDA // 4
    z = [[GAMMA1 - v for v in _unpack(sig[off + 640 * i:off + 640 * (i + 1)], 20, N)] for i in range(L)]
    h = _hint_unpack(sig[off + 640 * L:])
    if h is None or any(abs(v) >= GAMMA1 - BETA for p in z for v in p):
        return False
    a = _expand_a(rho)
    tr = _shake256(pk, 64)
    mu = _shake256(tr + bytes([0, len(ctx)]) + ctx + msg, 64)
    c_hat = ntt(_sample_in_ball(ct))
    z_hat = [ntt([v % Q for v in p]) for p in z]
    w1 = b""
    for i in range(K):
        t_hat = ntt([v << D for v in t1[i]])
        acc = [0] * N
        for j in range(L):
            aij, zj = a[i][j], z_hat[j]
            for n in range(N):
                acc[n] += aij[n] * zj[n]
        w = intt([(acc[n] - c_hat[n] * t_hat[n]) % Q for n in range(N)])
        w1 += _pack([_use_hint(h[i][n], w[n]) for n in range(N)], 4)
    return hmac.compare_digest(_shake256(mu + w1, LAMBDA // 4), ct)
