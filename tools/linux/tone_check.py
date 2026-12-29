#!/usr/bin/env python3
"""Check for a dominant tone in a window of a PCM16 or float32 WAV recording."""

import argparse
import cmath
import math
import struct
from pathlib import Path


def fft(samples):
    if len(samples) == 1:
        return samples
    even = fft(samples[::2])
    odd = fft(samples[1::2])
    rotated = [
        value * cmath.exp(-2j * math.pi * index / len(samples))
        for index, value in enumerate(odd)
    ]
    return [a + b for a, b in zip(even, rotated)] + [
        a - b for a, b in zip(even, rotated)
    ]


def wav_window(path, start, duration):
    with Path(path).open('rb') as wav:
        header = wav.read(12)
        if header[:4] != b'RIFF' or header[8:] != b'WAVE':
            raise ValueError('expected RIFF/WAVE')
        format_info = None
        while chunk := wav.read(8):
            name, length = struct.unpack('<4sI', chunk)
            end = wav.tell() + length + (length & 1)
            if name == b'fmt ':
                # OpenAL Soft writes WAVE_FORMAT_EXTENSIBLE, including for IEEE float.
                data = wav.read(min(length, 40))
                tag, channels, rate, _, stride, bits = struct.unpack_from('<HHIIHH', data)
                if (tag == 0xfffe and len(data) == 40
                        and data[26:40] == bytes.fromhex('000000001000800000aa00389b71')):
                    tag, = struct.unpack_from('<H', data, 24)
                encoding = {(1, 16): ('h', 32768), (3, 32): ('f', 1)}.get((tag, bits))
                if not encoding or not channels or not rate or stride != channels * (bits // 8):
                    raise ValueError('expected PCM16 or float32 WAV')
                format_info = rate, channels, stride, *encoding
            elif name == b'data' and format_info:
                rate, channels, stride, code, scale = format_info
                offset = round(start * rate) * stride
                if offset > length:
                    raise ValueError('recording window starts after the audio data')
                wav.seek(offset, 1)
                count = min(round(duration * rate) * stride, length - offset)
                return rate, channels, stride, code, scale, wav.read(count)
            wav.seek(end)
    raise ValueError('WAV has no readable audio data')


def dominant_tone(path, start, duration):
    rate, channels, stride, code, scale, frames = wav_window(path, start, duration)

    size = 4096
    weight = [0.5 - 0.5 * math.cos(2 * math.pi * i / size) for i in range(size)]
    power = [0.0] * (size // 2 + 1)
    block_size = size * stride
    blocks = len(frames) // block_size
    if not blocks:
        raise ValueError('recording window is too short')
    mean_square = 0.0
    for offset in range(0, blocks * block_size, block_size):
        samples = struct.unpack_from(f'<{size * channels}{code}', frames, offset)
        # Sum spectra so stereo channels with opposite phase still register.
        for channel in range(channels):
            signal = samples[channel::channels]
            average = sum(signal) / size
            centered = [sample - average for sample in signal]
            mean_square += sum(sample * sample for sample in centered)
            spectrum = fft([sample * w for sample, w in zip(centered, weight)])
            for index in range(1, len(power)):
                power[index] += abs(spectrum[index]) ** 2

    rms = math.sqrt(mean_square / (blocks * channels * size)) / scale
    if not math.isfinite(rms):
        raise ValueError('WAV contains non-finite samples')
    peak = max(range(1, len(power)), key=power.__getitem__)
    if rms < 0.001 or power[peak] < 0.3 * sum(power):
        return None
    if peak == len(power) - 1:
        return peak * rate / size
    left, middle, right = power[peak - 1:peak + 2]
    curvature = 2 * middle - left - right
    shift = 0.5 * (right - left) / curvature if curvature else 0
    return (peak + shift) * rate / size


def peak_band_rms(path, hz, start, duration):
    """Return the loudest short-window RMS near hz, regardless of other tones."""
    rate, channels, stride, code, scale, frames = wav_window(path, start, duration)
    count = round(duration * rate)
    if not count or len(frames) != count * stride:
        raise ValueError('incomplete recording window')
    size = min(rate // 20, count)
    if size < 2:
        raise ValueError('recording window is too short')
    window = [0.54 - 0.46 * math.cos(math.tau * i / size) for i in range(size)]
    kernels = [
        [weight * cmath.exp(-1j * math.tau * freq * i / rate)
         for i, weight in enumerate(window)]
        for freq in (hz * 0.98, hz, hz * 1.02)
    ]
    peak = 0.0
    step = max(1, size // 2)
    for offset in range(0, count - size + step, step):
        # Right-align the final block to include the tail with the same window and gain.
        samples = struct.unpack_from(f'<{size * channels}{code}', frames,
                                     min(offset, count - size) * stride)
        if not all(map(math.isfinite, samples)):
            raise ValueError('WAV contains non-finite samples')
        for channel in range(channels):
            signal = samples[channel::channels]
            for kernel in kernels:
                amplitude = abs(sum(sample * weight for sample, weight in zip(signal, kernel)))
                peak = max(peak, amplitude)
    return math.sqrt(2) * peak / (sum(window) * scale)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('wav')
    parser.add_argument('hz', type=float)
    parser.add_argument('--start', type=float, default=0, help='start time in seconds')
    parser.add_argument('--duration', type=float, default=1, help='window in seconds')
    args = parser.parse_args()
    if not (math.isfinite(args.hz) and math.isfinite(args.start) and
            math.isfinite(args.duration) and args.hz > 0 and args.start >= 0 and args.duration > 0):
        parser.error('expected a positive frequency and duration and a nonnegative start time')
    try:
        frequency = dominant_tone(args.wav, args.start, args.duration)
    except (OSError, ValueError, struct.error) as error:
        parser.exit(2, f'{error}\n')
    if frequency is None:
        print('no dominant tone')
        return 1
    print(f'dominant tone: {frequency:.1f} Hz (expected {args.hz:g} Hz)')
    return int(abs(frequency - args.hz) > 0.02 * args.hz)


if __name__ == '__main__':
    raise SystemExit(main())
