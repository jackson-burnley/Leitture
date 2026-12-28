"""
Vozes do Kokoro-82M: naturais, em português do Brasil, geradas no próprio computador.

- O modelo fica em vozes/kokoro/ (model.onnx + um .bin por voz), ao lado do app.
- O texto vira fonemas pelo espeak-ng (chamado direto pela DLL) e os fonemas viram áudio
  pelo Kokoro (onnxruntime).
- KokoroSynth tem os mesmos métodos e sinais do EdgeSynth, então o leitor usa os dois igual.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import threading
import uuid
import wave
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

VOICES = [
    ("pf_dora", "Dora (Brasil, feminina)"),
    ("pm_alex", "Alex (Brasil, masculina)"),
    ("pm_santa", "Santa (Brasil, masculina)"),
]
SAMPLE_RATE = 24000
MAX_TOKENS = 500            # o modelo aceita até 510 fonemas por vez
CACHE_LIMIT = 300 * 2**20   # os áudios são wav (grandes): guarda só os mais recentes

# fonemas que o modelo conhece e o número de cada um (config.json do Kokoro-82M)
_SYMBOLS = (
    ';:,.!?\u2014\u2026"()\u201c\u201d \u0303\u02a3\u02a5\u02a6\u02a8\u1d5d\uab67AIOQSTWY\u1d4a'
    'abcdefhijklmnopqrstuvwxyz\u0251\u0250\u0252\xe6\u03b2\u0254\u0255\xe7\u0256\xf0\u02a4\u0259'
    '\u025a\u025b\u025c\u025f\u0261\u0265\u0268\u026a\u029d\u026f\u0270\u014b\u0273\u0272\u0274'
    '\xf8\u0278\u03b8\u0153\u0279\u027e\u027b\u0281\u027d\u0282\u0283\u0288\u02a7\u028a\u028b'
    '\u028c\u0263\u0264\u03c7\u028e\u0292\u0294\u02c8\u02cc\u02d0\u02b0\u02b2\u2193\u2192\u2197'
    '\u2198\u1d7b')
_IDS = [
    1, 2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 31, 33, 35,
    36, 39, 41, 42, 43, 44, 45, 46, 47, 48, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63,
    64, 65, 66, 67, 68, 69, 70, 71, 72, 75, 76, 77, 78, 80, 81, 82, 83, 85, 86, 87, 90, 92, 99, 101,
    102, 103, 110, 111, 112, 113, 114, 115, 116, 118, 119, 120, 123, 125, 126, 128, 129, 130, 131,
    132, 133, 135, 136, 138, 139, 140, 142, 143, 147, 148, 156, 157, 158, 162, 164, 169, 171, 172,
    173, 177]
VOCAB = dict(zip(_SYMBOLS, _IDS, strict=True))

_TIE = "\u0361"
# dois sons que o Kokoro trata como um só
_PAIRS = {"a^ɪ": "I", "a^ʊ": "W", "d^z": "ʣ", "d^ʒ": "ʤ", "e^ɪ": "A", "o^ʊ": "O", "ə^ʊ": "Q",
          "t^s": "ʦ", "t^ʃ": "ʧ", "ɔ^ɪ": "Y"}
# pontuação que o modelo entende; ponto e vírgula entre dígitos ("3,5") ficam com o número
_PUNCT = re.compile(r"\s*(?:[;:!?…—()“”]|(?<!\d)[.,]|[.,](?!\d))+\s*")


def voice_dir_ok(folder: Path) -> list[tuple[str, str]]:
    """Vozes prontas para usar nessa pasta (lista vazia se o modelo não foi baixado)."""
    if not (folder / "model.onnx").is_file():
        return []
    return [(vid, label) for vid, label in VOICES if (folder / f"{vid}.bin").is_file()]


class _Espeak:
    """Texto em português -> fonemas. Só pode ser usado por uma thread."""

    def __init__(self):
        import espeakng_loader
        data = espeakng_loader.get_data_path()
        if not (Path(data) / "phontab").is_file():
            raise RuntimeError("faltam os dados de pronúncia do espeak-ng")
        # o espeak não abre caminho com acento em UTF-8 (ex.: C:\Users\João) e, se não achar os
        # dados, fecha o app inteiro: usa o nome curto da pasta, na codificação do Windows
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(data, buf, len(buf)):
            data = buf.value
        raw = data.encode("mbcs", "strict")
        if len(raw) > 150:
            raise RuntimeError(f"o caminho da pasta é comprido demais: {data}")
        self.lib = ctypes.CDLL(espeakng_loader.get_library_path())
        if self.lib.espeak_Initialize(2, 0, raw, 0) <= 0 or self.lib.espeak_SetVoiceByName(b"pt-br"):
            raise RuntimeError("não consegui iniciar o espeak-ng")
        self.lib.espeak_TextToPhonemes.restype = ctypes.c_char_p
        self.lib.espeak_TextToPhonemes.argtypes = [
            ctypes.POINTER(ctypes.c_char_p), ctypes.c_int, ctypes.c_int]

    def _words(self, text: str) -> str:
        ptr = ctypes.pointer(ctypes.c_char_p(text.encode("utf-8")))
        out = []
        while ptr.contents.value is not None:
            # texto em UTF-8; fonemas em IPA, com um sinal ligando os sons duplos
            ph = self.lib.espeak_TextToPhonemes(ptr, 1, 0x02 | 0x80 | ord(_TIE) << 8)
            if ph:
                out.append(ph.decode("utf-8"))
        s = re.sub(r"\([a-z-]+\)", "", " ".join(out)).replace(_TIE, "^")   # tira "(en)" de palavra estrangeira
        for a, b in _PAIRS.items():
            s = s.replace(a, b)
        return "".join(c for c in s if c in VOCAB).strip()

    def phonemes(self, text: str) -> str:
        text = re.sub(r"[«»\"„]", " ", text).replace("–", "—").replace("...", "…")
        out, pos = [], 0
        for m in _PUNCT.finditer(text):
            out += [self._words(text[pos:m.start()]), m.group()]
            pos = m.end()
        out.append(self._words(text[pos:]))
        return re.sub(r"\s+", " ", "".join(out)).strip()


def split_phonemes(ph: str, limit: int = MAX_TOKENS) -> list[str]:
    """Corta em partes que cabem no modelo, de preferência na pontuação."""
    parts = []
    while len(ph) > limit:
        head = ph[:limit]
        cut = max(head.rfind(c) for c in ".!?…;:")
        if cut < limit // 3:
            cut = head.rfind(",")
        if cut < limit // 3:
            cut = head.rfind(" ")
        if cut < limit // 3:
            cut = limit - 1
        parts.append(ph[:cut + 1].strip())
        ph = ph[cut + 1:].strip()
    return [p for p in parts + [ph] if p]


class KokoroSynth(QObject):
    """Gera um wav por trecho, um de cada vez, numa thread própria."""
    ready = Signal(str, str)    # chave, caminho do wav
    failed = Signal(str, str)   # chave, erro
    _done = Signal(str, object, str)   # interno (thread da voz -> thread da janela)

    def __init__(self, folder: Path, cache_dir: Path):
        super().__init__()
        self.folder, self.cache_dir = folder, cache_dir
        self.pending: dict[str, dict] = {}   # só a thread da janela mexe aqui
        self._queue: list[dict] = []         # protegida por _cond
        self._cond = threading.Condition()
        self._warm = False
        self._thread: threading.Thread | None = None
        self._session = self._espeak = None  # só a thread da voz mexe aqui
        self._styles: dict = {}
        self._made = 0
        self._done.connect(self._on_done)

    # ----- mesma interface do EdgeSynth -----
    @staticmethod
    def key_for(text: str, voice: str, rate: str) -> str:
        return hashlib.sha1(f"kokoro1|{voice}|{rate}|{text}".encode("utf-8")).hexdigest()

    def path_for(self, key: str) -> Path:
        return self.cache_dir / f"{key}.wav"

    def is_cached(self, key: str) -> bool:
        return self.path_for(key).exists()

    def request(self, text: str, voice: str, rate: str, urgent=False) -> str:
        key = self.key_for(text, voice, rate)
        if self.is_cached(key):
            path = str(self.path_for(key))
            QTimer.singleShot(0, lambda: self.ready.emit(key, path))
            return key
        with self._cond:
            job = self.pending.get(key)
            if job is None:
                job = {"key": key, "text": text, "voice": voice, "rate": rate,
                       "cancel": False, "run": None}
                self.pending[key] = job
                self._queue.append(job)
            if urgent and job in self._queue:   # é o trecho que a pessoa está esperando
                self._queue.remove(job)
                self._queue.insert(0, job)
            self._cond.notify()
        self._ensure_thread()
        return key

    def keep_only(self, keys: set[str]):
        """Cancela o que não interessa mais, inclusive o que está sendo gerado agora."""
        with self._cond:
            for key in [k for k in self.pending if k not in keys]:
                self._cancel(self.pending.pop(key))

    def warm_up(self):
        """Carrega o modelo já (~1 s), para o primeiro Ler não esperar por isso."""
        with self._cond:
            self._warm = True
            self._cond.notify()
        self._ensure_thread()

    # ----- interno -----
    def _cancel(self, job: dict):
        job["cancel"] = True
        if job in self._queue:
            self._queue.remove(job)
        if job["run"] is not None:
            job["run"].terminate = True

    def _ensure_thread(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def _on_done(self, key: str, job: dict, err: str):
        if self.pending.get(key) is not job:
            return   # cancelado
        del self.pending[key]
        if err:
            self.failed.emit(key, err)
        else:
            self.ready.emit(key, str(self.path_for(key)))

    def _loop(self):
        while True:
            with self._cond:
                while not self._queue and not self._warm:
                    self._cond.wait()
                self._warm = False
                job = self._queue.pop(0) if self._queue else None
            err = ""
            try:
                self._load()
                if job:
                    self._generate(job)
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
            if job is None or job["cancel"]:
                continue
            try:
                self._done.emit(job["key"], job, err)
            except RuntimeError:
                return   # o app está fechando

    def _load(self):
        if self._session is not None:
            return
        import onnxruntime as ort
        self._trim_cache()
        self._espeak = self._espeak or _Espeak()
        opts = ort.SessionOptions()
        # deixa um núcleo livre para a janela não engasgar
        opts.intra_op_num_threads = max(1, (os.cpu_count() or 4) // 2 - 1)
        self._session = ort.InferenceSession(
            str(self.folder / "model.onnx"), opts, providers=["CPUExecutionProvider"])

    def _style(self, voice: str):
        import numpy as np
        if voice not in self._styles:
            self._styles[voice] = np.fromfile(
                self.folder / f"{voice}.bin", np.float32).reshape(-1, 1, 256)
        return self._styles[voice]

    def _generate(self, job: dict):
        import numpy as np
        import onnxruntime as ort
        speed = 1 + int(job["rate"].rstrip("%")) / 100
        style = self._style(job["voice"])
        audio = []
        for part in split_phonemes(self._espeak.phonemes(job["text"])):
            ids = [VOCAB[c] for c in part]
            with self._cond:
                if job["cancel"]:
                    return
                run = job["run"] = ort.RunOptions()
            audio.append(self._session.run(None, {
                "input_ids": np.array([[0, *ids, 0]], np.int64),
                "style": style[min(len(ids), len(style) - 1)],
                "speed": np.array([speed], np.float32)}, run)[0].ravel())
        # trecho sem nada para falar (ex.: só símbolos) vira um silêncio curto
        data = np.concatenate(audio) if audio else np.zeros(SAMPLE_RATE // 5, np.float32)
        pcm = (np.clip(data, -1, 1) * 32767).astype("<i2").tobytes()
        path = self.path_for(job["key"])
        tmp = path.with_name(f"{path.stem}.{uuid.uuid4().hex[:8]}.part")
        try:
            with wave.open(str(tmp), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SAMPLE_RATE)
                w.writeframes(pcm)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        self._made += 1
        if self._made % 50 == 0:
            self._trim_cache()

    def _trim_cache(self):
        files = []
        for p in self.cache_dir.glob("*.wav"):
            try:
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
        total = sum(f[1] for f in files)
        for _, size, p in sorted(files, key=lambda f: f[0]):
            if total <= CACHE_LIMIT:
                break
            try:
                p.unlink()
                total -= size
            except OSError:
                pass   # está tocando agora
