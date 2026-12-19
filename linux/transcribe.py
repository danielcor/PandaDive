"""Stream 16 kHz mono PCM in, emit rolling transcripts and one endpoint as JSON lines."""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

RATE = 16000
BLOCK = 2048
PAUSE = RATE * 3 // 2


def emit(event, text=""):
    print(json.dumps({"event": event, "text": text}), flush=True)


def main():
    os.environ["HF_HUB_OFFLINE"] = "1"
    import numpy as np
    from faster_whisper import WhisperModel
    from faster_whisper.vad import get_speech_timestamps

    model = WhisperModel("small.en", device="cpu", compute_type="int8", cpu_threads=4,
                         local_files_only=True)

    def decode(samples):
        segments, _ = model.transcribe(samples, language="en", beam_size=1,
                                       without_timestamps=True, condition_on_previous_text=False)
        return " ".join(segment.text.strip() for segment in segments)

    # Keep listening while Whisper runs. Only decode the latest snapshot, never a
    # backlog of partial requests. Speech detection runs on a short sliding window.
    audio = np.empty(RATE * 60, dtype=np.float32)
    size = last_voice = snapshot = 0
    pending = None
    text = ""
    with ThreadPoolExecutor(max_workers=1) as worker:
        while size + BLOCK <= len(audio):
            raw = sys.stdin.buffer.read(BLOCK * 2)
            if len(raw) != BLOCK * 2:
                return  # A broken input stream is never permission to submit.
            audio[size:size + BLOCK] = np.frombuffer(raw, dtype="<i2") / 32768
            size += BLOCK
            offset = max(0, size - 32 * BLOCK)
            speech = get_speech_timestamps(audio[offset:size].copy(), min_speech_duration_ms=160,
                                           min_silence_duration_ms=200, speech_pad_ms=0)
            if speech:
                last_voice = max(last_voice, offset + speech[-1]["end"])
            if not last_voice:
                if size >= RATE * 10:
                    emit("silence")
                    return
                continue

            if pending and pending.done():
                text = pending.result()
                pending = None
                if text:
                    emit("partial", text)

            if size - last_voice >= PAUSE:
                emit("end")
                if pending:
                    text = pending.result()
                # Reuse a completed decode only if it includes the end of speech.
                if snapshot < last_voice + BLOCK or not text:
                    text = decode(audio[:last_voice + 2 * BLOCK])
                emit("final", text)
                return

            if pending is None and last_voice + BLOCK > snapshot and size - snapshot >= RATE // 2:
                snapshot = size
                pending = worker.submit(decode, audio[:snapshot].copy())
        emit("limit")


if __name__ == "__main__":
    main()
