"""
Volume acima de 100%: amplifica o áudio já gerado, com um limitador para não estourar.

O Qt só vai até 100%. Daí para cima o trecho é aberto, multiplicado e devolvido como wav. O limitador abaixa só os picos (como um compressor), então a voz fica mais alta sem chiar.
"""

from __future__ import annotations

import io
import wave

from PySide6.QtCore import QObject, QUrl
from PySide6.QtMultimedia import QAudioDecoder, QAudioFormat

MAX_PERCENT = 300
CEILING = 0.97      # nenhum pico passa disso
RATE = 24000


def amplify(samples, gain: float):
    """samples: float entre -1 e 1. Devolve com o ganho e os picos contidos."""
    import numpy as np
    x = np.asarray(samples, np.float32) * gain
    block = RATE // 200   # 5 ms
    n = -(-len(x) // block)
    if n == 0:
        return x
    peaks = np.abs(np.pad(x, (0, n * block - len(x)))).reshape(n, block).max(axis=1)
    need = np.minimum(1.0, CEILING / np.maximum(peaks, 1e-6))
    # abaixa um pouco antes do pico e solta aos poucos depois, sem degraus
    side = 6
    wide = np.lib.stride_tricks.sliding_window_view(
        np.pad(need, 2 * side, mode="edge"), 2 * side + 1).min(axis=1)
    smooth = np.convolve(wide, np.ones(2 * side + 1) / (2 * side + 1), mode="valid")
    curve = np.interp(np.arange(len(x)), np.arange(n) * block + block / 2, smooth)
    return np.clip(x * curve.astype(np.float32), -CEILING, CEILING)


def to_wav(samples) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((samples * 32767).astype("<i2").tobytes())
    return out.getvalue()


class Decoder(QObject):
    """Abre um mp3/wav e entrega as amostras: done(samples), ou done(None) se não conseguir."""

    def __init__(self, path: str, done, parent=None):
        super().__init__(parent)
        self._done, self._data = done, []
        fmt = QAudioFormat()
        fmt.setSampleRate(RATE)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        self._dec = QAudioDecoder(self)
        self._dec.setAudioFormat(fmt)
        self._dec.bufferReady.connect(self._read)
        self._dec.finished.connect(self._finish)
        self._dec.error.connect(lambda *_: self._end(None))
        self._dec.setSource(QUrl.fromLocalFile(path))
        self._dec.start()

    def _read(self):
        while self._dec.bufferAvailable():
            self._data.append(bytes(self._dec.read().constData()))

    def _finish(self):
        import numpy as np
        self._read()
        raw = b"".join(self._data)
        self._end(np.frombuffer(raw, "<i2").astype(np.float32) / 32768 if raw else None)

    def _end(self, samples):
        done, self._done = self._done, None
        if done:
            done(samples)
        self.deleteLater()
