#!/usr/bin/env python3

import argparse
import re
import sys
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import serial
except ImportError:
    serial = None


MARKER = "Capture finished"
META_REGEX = re.compile(r"sample_rate=(\d+)\s+data_len=(\d+)")


@dataclass
class CaptureMeta:
    sample_rate: int
    data_len: int


def parse_byte_array_line(line: str) -> bytes:
    values = [int(token) for token in re.findall(r"\d+", line)]
    if not values:
        raise ValueError("No numeric samples found in line")

    out = bytearray()
    for value in values:
        if value < 0 or value > 255:
            raise ValueError(f"Sample out of range [0,255]: {value}")
        out.append(value)
    return bytes(out)


def save_u8_as_wav(samples_u8: bytes, output_file: Path, sample_rate: int) -> None:
    pcm16 = bytearray()
    for sample in samples_u8:
        centered = sample - 128
        sample_i16 = centered << 8
        pcm16.extend(sample_i16.to_bytes(2, byteorder="little", signed=True))

    with wave.open(str(output_file), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(pcm16))


def wait_for_capture_marker(ser: Any, timeout_s: float) -> None:
    deadline = time.time() + timeout_s

    while time.time() < deadline:
        raw = ser.readline()
        if not raw:
            continue

        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue

        if MARKER in line:
            return

    raise TimeoutError(f"Timed out after {timeout_s:.1f}s waiting for marker '{MARKER}'")


def parse_metadata_line(line: str) -> CaptureMeta | None:
    match = META_REGEX.search(line)
    if match is None:
        return None
    return CaptureMeta(sample_rate=int(match.group(1)), data_len=int(match.group(2)))


def wait_for_metadata(ser: Any, timeout_s: float, fallback_sample_rate: int) -> CaptureMeta:
    deadline = time.time() + timeout_s

    while time.time() < deadline:
        raw = ser.readline()
        if not raw:
            continue

        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue

        meta = parse_metadata_line(line)
        if meta is not None:
            return meta

    return CaptureMeta(sample_rate=fallback_sample_rate, data_len=0)


def print_progress(current: int, total: int) -> None:
    width = 32
    ratio = current / total if total else 1.0
    filled = int(ratio * width)
    bar = "#" * filled + "-" * (width - filled)
    percent = int(ratio * 100)
    print(f"\rDownloading: [{bar}] {percent:3d}% ({current}/{total})", end="", flush=True)


def read_samples_with_progress(ser: Any, expected_len: int, timeout_s: float) -> bytes:
    if expected_len <= 0:
        line = ser.readline().decode("utf-8", errors="replace")
        samples = parse_byte_array_line(line)
        print(f"Downloading: parsed {len(samples)} samples")
        return samples

    samples = bytearray()
    token = []
    last_data_time = time.time()
    last_printed = -1

    while len(samples) < expected_len:
        if time.time() - last_data_time > timeout_s:
            raise TimeoutError(
                f"Timed out while receiving samples ({len(samples)}/{expected_len})"
            )

        chunk = ser.read(512)
        if not chunk:
            continue

        last_data_time = time.time()
        for byte in chunk:
            if 48 <= byte <= 57:
                token.append(byte)
                continue

            if token:
                value = int(bytes(token).decode("ascii"))
                token.clear()
                if value < 0 or value > 255:
                    raise ValueError(f"Sample out of range [0,255]: {value}")
                samples.append(value)

                if len(samples) == expected_len:
                    break

        progress = int(len(samples) * 100 / expected_len)
        if progress != last_printed:
            print_progress(len(samples), expected_len)
            last_printed = progress

    print()
    return bytes(samples)


def sanitize_tag(tag: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", tag.strip())
    return cleaned or "untagged"


def default_output_name(tag: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"capture_{sanitize_tag(tag)}_{stamp}.wav"


def make_output_path(base_output: Path, tag: str, capture_index: int, continuous: bool) -> Path:
    safe_tag = sanitize_tag(tag)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    if continuous:
        if base_output.suffix:
            directory = base_output.parent
            prefix = base_output.stem
        else:
            directory = base_output
            prefix = "capture"

        directory.mkdir(parents=True, exist_ok=True)
        filename = f"{prefix}_{safe_tag}_{stamp}_{capture_index:04d}.wav"
        return directory / filename

    if base_output.suffix:
        return base_output

    base_output.mkdir(parents=True, exist_ok=True)
    return base_output / default_output_name(safe_tag)


def demo_line() -> str:
    period = 64
    amplitude = 110
    offset = 128
    count = 16000
    values = []
    for i in range(count):
        phase = i % period
        tri = phase / (period / 2) if phase < period / 2 else 2 - (phase / (period / 2))
        sample = int(offset + amplitude * (tri * 2 - 1))
        sample = max(0, min(255, sample))
        values.append(str(sample))
    return " ".join(values)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read serial output, detect 'Capture finished', parse next line as "
            "byte array, and save to WAV."
        )
    )
    parser.add_argument("--port", help="Serial port, e.g. /dev/ttyACM0")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baudrate")
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=16000,
        help="Fallback WAV sample rate in Hz when metadata is not available",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=1000.0,
        help="Seconds to wait for marker + data line",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output path. File path for --once or directory for continuous mode.",
    )
    parser.add_argument(
        "--tag",
        type=str,
        default="audio",
        help="Tag included in generated WAV file names",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Capture only one array and exit (default: continuous capture)",
    )
    parser.add_argument(
        "--max-captures",
        type=int,
        default=0,
        help="Stop after N captures in continuous mode (0 = unlimited)",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Generate a demo WAV without serial (for quick validation)",
    )
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    base_output: Path = args.output if args.output is not None else Path(default_output_name(args.tag))
    continuous = not args.once
    max_captures = args.max_captures if args.max_captures > 0 else None

    if args.demo:
        line = demo_line()
        samples = parse_byte_array_line(line)
        output_file = make_output_path(base_output, args.tag, 0, continuous=False)
        output_file.parent.mkdir(parents=True, exist_ok=True)
        save_u8_as_wav(samples, output_file, args.sample_rate)
        print(f"Demo WAV saved: {output_file} ({len(samples)} samples @ {args.sample_rate} Hz)")
        return 0

    if serial is None:
        print("Missing dependency: pyserial", file=sys.stderr)
        print("Install with: pip install pyserial", file=sys.stderr)
        return 2

    if not args.port:
        print("--port is required unless --demo is used", file=sys.stderr)
        return 2

    print(f"Opening {args.port} @ {args.baud}...")
    capture_count = 0
    print("Waiting for captures... Press Ctrl+C to stop.")

    try:
        with serial.Serial(args.port, args.baud, timeout=0.5) as ser:
            while True:
                wait_for_capture_marker(ser, args.timeout)
                meta = wait_for_metadata(ser, args.timeout, args.sample_rate)
                if meta.data_len > 0:
                    print(
                        f"Capture {capture_count + 1}: sample_rate={meta.sample_rate} Hz, "
                        f"data_len={meta.data_len}"
                    )
                else:
                    print(
                        f"Capture {capture_count + 1}: metadata not found, "
                        f"using fallback sample_rate={meta.sample_rate} Hz"
                    )

                samples = read_samples_with_progress(ser, meta.data_len, args.timeout)

                output_file = make_output_path(base_output, args.tag, capture_count, continuous)
                output_file.parent.mkdir(parents=True, exist_ok=True)
                save_u8_as_wav(samples, output_file, meta.sample_rate)

                duration_s = len(samples) / float(meta.sample_rate)
                print(
                    f"Capture {capture_count + 1}: {len(samples)} samples "
                    f"@ {meta.sample_rate} Hz ({duration_s:.3f}s) -> {output_file}"
                )

                capture_count += 1

                if not continuous:
                    break
                if max_captures is not None and capture_count >= max_captures:
                    break
    except KeyboardInterrupt:
        print("Stopped by user.")

    print(f"Total captures saved: {capture_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
