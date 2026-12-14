"""
Leitture: leitor de PDF com leitura em voz alta.

- Abre um PDF e mostra as páginas para leitura.
- Lê o texto em voz alta, parágrafo por parágrafo, marcando em amarelo
  o parágrafo que está sendo lido (e rolando a página até ele).
- Vozes neurais da Microsoft (online, via edge-tts) ou vozes do Windows (offline).
- Clique e arraste para selecionar um trecho: ao soltar aparecem as opções
  (sublinhar, sublinhar e anotar, ler dali, copiar). Botão direito num trecho
  sublinhado: editar anotação / remover.
  A aba "Sublinhados" lista tudo que foi sublinhado, com as anotações
  (salvas em programa/anotacoes/, um JSON por PDF).
- Aba "Resumo": frases principais do PDF escolhidas sem IA (TextRank, em resumo.py),
  em três tamanhos, com opção de ouvir só o resumo e de destacar as frases no PDF.

Atalhos: Espaço = ler/pausar · ← → = parágrafo anterior/próximo ·
Ctrl+O = abrir · Ctrl + roda do mouse / Ctrl +/- = zoom · clique num parágrafo = ler dali ·
Ctrl+U = sublinhar o parágrafo atual · Ctrl+B = mostrar/ocultar a aba de sublinhados.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
import tempfile
import unicodedata
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pymupdf
import edge_tts

import resumo

from PySide6.QtCore import (
    QEventLoop, QObject, QPoint, QPointF, QRectF, QSettings, QSize, Qt, QTimer, QUrl, Signal,
)
from PySide6.QtGui import (
    QAction, QColor, QFont, QIcon, QImage, QKeySequence, QPainter, QPalette, QPen, QPixmap,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtTextToSpeech import QTextToSpeech
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDockWidget, QRadioButton, QFileDialog, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QSlider, QStyle, QTabWidget, QToolBar, QVBoxLayout, QWidget,
)

APP_NAME = "Leitture"
if getattr(sys, "frozen", False):
    # executável (PyInstaller): dados ficam ao lado do .exe; ícone vem de dentro do pacote
    APP_DIR = Path(sys.executable).resolve().parent
    RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
else:
    APP_DIR = RES_DIR = Path(__file__).resolve().parent
NOTES_DIR = APP_DIR / "anotacoes"
CACHE_DIR = Path(tempfile.gettempdir()) / "leitor_pdf_tts"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Vozes neurais (online). A primeira é a padrão.
EDGE_VOICES = [
    ("pt-BR-FranciscaNeural", "Francisca (Brasil, feminina)"),
    ("pt-BR-AntonioNeural", "Antonio (Brasil, masculina)"),
    ("pt-BR-ThalitaMultilingualNeural", "Thalita (Brasil, feminina)"),
    ("pt-PT-RaquelNeural", "Raquel (Portugal, feminina)"),
    ("pt-PT-DuarteNeural", "Duarte (Portugal, masculina)"),
    ("en-US-AvaMultilingualNeural", "Ava (inglês EUA, feminina)"),
    ("en-US-AndrewMultilingualNeural", "Andrew (inglês EUA, masculina)"),
    ("en-US-EmmaMultilingualNeural", "Emma (inglês EUA, feminina)"),
    ("en-US-BrianMultilingualNeural", "Brian (inglês EUA, masculina)"),
    ("es-ES-ElviraNeural", "Elvira (espanhol, feminina)"),
    ("es-MX-JorgeNeural", "Jorge (espanhol MX, masculina)"),
]

HIGHLIGHT_FILL = QColor(255, 214, 10, 80)
HIGHLIGHT_BORDER = QColor(232, 170, 0, 220)
HOVER_FILL = QColor(70, 130, 255, 28)
UNDERLINE_COLOR = QColor(214, 48, 49)
SELECTION_FILL = QColor(51, 144, 255, 80)
SUMMARY_FILL = QColor(46, 204, 113, 55)   # verde suave: frases escolhidas pelo resumo
MUTED_TEXT = "#9aa0a6"                    # texto secundário legível no tema claro e no escuro
VIEW_BG = QColor(82, 86, 89)


# --------------------------------------------------------------------------
# Extração de parágrafos
# --------------------------------------------------------------------------

@dataclass
class Paragraph:
    page: int
    rects: list[pymupdf.Rect]   # mais de um quando o parágrafo continua na outra coluna
    text: str
    lines: list[pymupdf.Rect] = field(default_factory=list)   # uma por linha visual (sublinhado)

    @property
    def rect(self) -> pymupdf.Rect:
        return self.rects[0]

    @property
    def key(self) -> str:
        """Identificador estável do parágrafo (página + texto), usado para salvar sublinhados."""
        return f"{self.page}:{hashlib.sha1(self.text.encode('utf-8')).hexdigest()[:16]}"


def _visual_lines(rects: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    """Junta pedaços que estão na mesma linha visual (mesma altura e coluna)."""
    out: list[pymupdf.Rect] = []
    for r in rects:
        for i, o in enumerate(out):
            overlap = min(o.y1, r.y1) - max(o.y0, r.y0)
            near = r.x0 <= o.x1 + 20 and o.x0 <= r.x1 + 20
            if overlap > 0.5 * min(o.height, r.height) and near:
                out[i] = o | r
                break
        else:
            out.append(pymupdf.Rect(r))
    return out


_END_PUNCT = tuple('.!?:;"”»)…')
_PAGE_NUM = re.compile(r"^(\d{1,4}|[ivxlcdm]{1,6}|p\.?\s*\d+|\d+\s*/\s*\d+)$", re.I)
_CITATION = re.compile(r"^[\s\d,\-–—*†‡a-z]{1,15}$")


def split_chunks(text: str, first: int = 220, rest: int = 650) -> list[str]:
    """Divide o parágrafo em pedaços por frase: o primeiro é curto para a voz começar logo."""
    sents = re.split(r"(?<=[.!?…;:])\s+", text)
    chunks: list[str] = []
    cur = ""
    for s in sents:
        limit = first if not chunks else rest
        if cur and len(cur) + 1 + len(s) > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks or [text]


def _clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("\xad", "")
    return re.sub(r"\s+", " ", text).strip()


def _join_lines(lines: list[str]) -> str:
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if not out:
            out = ln
        elif out.endswith("-") and ln[:1].islower():
            out = out[:-1] + ln  # palavra hifenizada no fim da linha
        else:
            out += " " + ln
    return _clean(out)


def extract_paragraphs(doc: pymupdf.Document) -> list[Paragraph]:
    paras: list[Paragraph] = []
    for pno, page in enumerate(doc):
        page_paras: list[tuple[pymupdf.Rect, list[str], float, list[pymupdf.Rect]]] = []
        # ordem do próprio arquivo: costuma respeitar colunas melhor que ordenar por posição
        data = page.get_text("dict", sort=False)
        for block in data["blocks"]:
            if block.get("type") != 0:
                continue
            cur_lines: list[str] = []
            cur_lrects: list[pymupdf.Rect] = []
            cur_rect: pymupdf.Rect | None = None
            prev_bottom = None
            line_h = 0.0
            for line in block["lines"]:
                # ignora números de citação sobrescritos (ex.: "vigília¹" não vira "vigília um")
                txt = "".join(s["text"] for s in line["spans"]
                              if not (s["flags"] & 1 and _CITATION.match(s["text"])))
                if not txt.strip():
                    continue
                r = pymupdf.Rect(line["bbox"])
                h = max(r.height, 1.0)
                # espaço grande entre linhas = parágrafo novo dentro do mesmo bloco
                if prev_bottom is not None and (r.y0 - prev_bottom) > 0.9 * max(line_h, h):
                    page_paras.append((cur_rect, cur_lines, line_h, cur_lrects))
                    cur_lines, cur_lrects, cur_rect = [], [], None
                cur_lines.append(txt)
                cur_lrects.append(r)
                cur_rect = r if cur_rect is None else cur_rect | r
                prev_bottom = r.y1
                line_h = h
            if cur_lines:
                page_paras.append((cur_rect, cur_lines, line_h, cur_lrects))

        # junta blocos que são continuação do mesmo parágrafo (PDFs que quebram por linha)
        merged: list[tuple[list[pymupdf.Rect], list[str], float, list[pymupdf.Rect]]] = []
        for rect, lines, lh, lrects in page_paras:
            if merged:
                prects, plines, plh, plrects = merged[-1]
                prect = prects[-1]
                ptxt = _join_lines(plines)
                first = lines[0].strip()[:1]
                continues = (not ptxt.endswith(_END_PUNCT)) and first and not first.isupper()
                gap = rect.y0 - prect.y1
                same_col = abs(rect.x0 - prect.x0) < 25 or (prect.x0 - 2 <= rect.x0 <= prect.x1)
                if continues and same_col and -2 < gap < 0.6 * max(lh, plh):
                    merged[-1] = (prects[:-1] + [prect | rect], plines + lines, lh, plrects + lrects)
                    continue
                # continuação no topo da coluna seguinte
                if continues and rect.x0 >= prect.x1 - 5 and rect.y0 < prect.y0:
                    merged[-1] = (prects + [rect], plines + lines, lh, plrects + lrects)
                    continue
            merged.append(([rect], lines, lh, lrects))

        for rects, lines, _, lrects in merged:
            text = _join_lines(lines)
            if not text or _PAGE_NUM.match(text):
                continue
            if not any(ch.isalnum() for ch in text):
                continue
            paras.append(Paragraph(pno, rects, text, _visual_lines(lrects)))
    return paras


# --------------------------------------------------------------------------
# Sublinhados e anotações (um arquivo JSON por PDF, na pasta "anotacoes")
# --------------------------------------------------------------------------

class AnnotationStore:
    """Guarda os parágrafos sublinhados e suas anotações.

    O arquivo é identificado pelo conteúdo do PDF (não pelo caminho), então
    renomear ou mover o PDF não perde as anotações.
    """

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.file: Path | None = None
        self.pdf_name = ""

    @staticmethod
    def fingerprint(path: str) -> str:
        h = hashlib.sha1()
        size = os.path.getsize(path)
        h.update(str(size).encode())
        with open(path, "rb") as f:
            h.update(f.read(1 << 20))
            if size > (1 << 20):
                f.seek(max(0, size - (1 << 16)))
                h.update(f.read())
        return h.hexdigest()[:20]

    def load(self, pdf_path: str, paras: list[Paragraph]):
        NOTES_DIR.mkdir(parents=True, exist_ok=True)
        self.pdf_name = Path(pdf_path).name
        self.file = NOTES_DIR / f"{self.fingerprint(pdf_path)}.json"
        self.items = {}
        if self.file.exists():
            try:
                self.items = json.loads(self.file.read_text("utf-8")).get("itens", {})
            except (OSError, ValueError):
                self.items = {}
        # versão antiga: sublinhado era o parágrafo inteiro, guardado pela chave do parágrafo
        old = [k for k, v in self.items.items() if "retangulos" not in v]
        if old:
            by_key = {p.key: p for p in paras}
            by_text = {p.text: p for p in paras}
            for k in old:
                item = self.items.pop(k)
                para = by_key.get(k) or by_text.get(item.get("texto", ""))
                rects = (para.lines or para.rects) if para else []
                item["retangulos"] = [[round(c, 2) for c in r] for r in rects]
                if para:
                    item["pagina"] = para.page + 1
                self.items[self._new_id()] = item
            try:
                self.file.with_suffix(".bak").write_text(
                    self.file.read_text("utf-8"), "utf-8")   # cópia de segurança
            except OSError:
                pass
            self.save()

    @staticmethod
    def _new_id() -> str:
        return uuid.uuid4().hex[:12]

    def save(self):
        if not self.file:
            return
        data = {"arquivo": self.pdf_name, "versao": 2, "itens": self.items}
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, self.file)

    def note(self, hid: str) -> str:
        return self.items.get(hid, {}).get("nota", "")

    def add(self, page: int, text: str, rects: list[pymupdf.Rect]) -> str:
        """Cria um sublinhado. page começa em 0; rects em coordenadas do PDF."""
        hid = self._new_id()
        self.items[hid] = {
            "pagina": page + 1, "texto": text, "nota": "",
            "retangulos": [[round(c, 2) for c in r] for r in rects],
            "criado": datetime.now().isoformat(timespec="seconds"),
        }
        self.save()
        return hid

    def remove(self, hid: str):
        if self.items.pop(hid, None) is not None:
            self.save()

    def set_note(self, hid: str, text: str):
        if hid in self.items:
            self.items[hid]["nota"] = text
            self.save()


# --------------------------------------------------------------------------
# Síntese de voz online (edge-tts) com cache em disco e pré-carregamento
# --------------------------------------------------------------------------

class EdgeSynth(QObject):
    ready = Signal(str, str)    # chave, caminho do mp3
    failed = Signal(str, str)   # chave, erro

    def __init__(self):
        super().__init__()
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.pending: set[str] = set()

    @staticmethod
    def key_for(text: str, voice: str, rate: str) -> str:
        return hashlib.sha1(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()

    def path_for(self, key: str) -> Path:
        return CACHE_DIR / f"{key}.mp3"

    def is_cached(self, key: str) -> bool:
        p = self.path_for(key)
        return p.exists() and p.stat().st_size > 0

    def request(self, text: str, voice: str, rate: str) -> str:
        key = self.key_for(text, voice, rate)
        path = self.path_for(key)
        if path.exists() and path.stat().st_size > 0:
            QTimer.singleShot(0, lambda: self.ready.emit(key, str(path)))
        elif key not in self.pending:
            self.pending.add(key)
            self.pool.submit(self._work, key, text, voice, rate, path)
        return key

    def _work(self, key, text, voice, rate, path: Path):
        tmp = path.with_suffix(".part")
        try:
            async def run():
                comm = edge_tts.Communicate(text, voice, rate=rate)
                await comm.save(str(tmp))
            asyncio.run(run())
            os.replace(tmp, path)
            self.pending.discard(key)
            self.ready.emit(key, str(path))
        except Exception as e:  # noqa: BLE001
            self.pending.discard(key)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            self.failed.emit(key, f"{type(e).__name__}: {e}")


# --------------------------------------------------------------------------
# Leitor: controla a fila de parágrafos e o áudio
# --------------------------------------------------------------------------

class Reader(QObject):
    currentChanged = Signal(int)
    stateChanged = Signal(str)        # "parado", "carregando", "lendo", "pausado"
    onlineFailed = Signal(str)

    PREFETCH = 2

    def __init__(self):
        super().__init__()
        self.paras: list[Paragraph] = []
        self.current = -1
        self.state = "parado"
        self.voice = ("edge", EDGE_VOICES[0][0])
        self.speed = 1.0
        self.chunk = 0
        self._chunk_cache: dict[int, list[str]] = {}
        self._waiting_key: str | None = None

        self.synth = EdgeSynth()
        self.synth.ready.connect(self._on_ready)
        self.synth.failed.connect(self._on_failed)

        self.player = QMediaPlayer()
        self.audio = QAudioOutput()
        self.audio.setVolume(1.0)
        self.player.setAudioOutput(self.audio)
        self.player.mediaStatusChanged.connect(self._on_media_status)
        self.use_player_rate = (
            self.player.pitchCompensationAvailability()
            != QMediaPlayer.PitchCompensationAvailability.Unavailable
        )
        if self.use_player_rate:
            self.player.setPitchCompensation(True)

        self.local = QTextToSpeech()
        self.local.stateChanged.connect(self._on_local_state)
        self._said_gen = 0

    # ----- configuração -----
    def set_paragraphs(self, paras):
        self.stop()
        self.paras = paras
        self._chunk_cache = {}
        self.current = -1
        self.chunk = 0

    def local_voices(self):
        return list(self.local.availableVoices())

    def set_voice(self, voice):
        if voice == self.voice:
            return
        self.voice = voice
        if self.state in ("lendo", "carregando"):
            self._start(self.current)
        elif self.state == "pausado":
            self._halt_audio()
            self._set_state("parado")

    def set_speed(self, speed: float):
        self.speed = speed
        if self.voice[0] == "edge":
            if self.use_player_rate:
                self.player.setPlaybackRate(speed)
            elif self.state in ("lendo", "carregando"):
                self._start(self.current)
        else:
            self.local.setRate(max(-1.0, min(1.0, speed - 1.0)))

    def _edge_rate(self) -> str:
        if self.use_player_rate:
            return "+0%"
        pct = round((self.speed - 1.0) * 100)
        return f"{pct:+d}%"

    # ----- comandos -----
    def play_from(self, idx: int):
        if not self.paras:
            return
        idx = max(0, min(idx, len(self.paras) - 1))
        self._start(idx)

    def toggle(self):
        if self.state == "lendo":
            self.pause()
        elif self.state == "pausado":
            self.resume()
        elif self.state == "carregando":
            self.stop()
        else:
            self.play_from(self.current if self.current >= 0 else 0)

    def pause(self):
        if self.state != "lendo":
            return
        if self.voice[0] == "edge":
            self.player.pause()
        else:
            self.local.pause()
        self._set_state("pausado")

    def resume(self):
        if self.state != "pausado":
            return
        if self.voice[0] == "edge":
            if self.player.mediaStatus() in (QMediaPlayer.MediaStatus.NoMedia,
                                              QMediaPlayer.MediaStatus.EndOfMedia):
                # pausou enquanto o próximo trecho ainda era gerado
                self._set_state("carregando")
                self._play_chunk(self.chunk)
                return
            self.player.play()
        else:
            self.local.resume()
        self._set_state("lendo")

    def stop(self):
        self._set_state("parado")
        self._halt_audio()

    def next(self):
        if self.paras and self.current < len(self.paras) - 1:
            self._jump(self.current + 1)

    def prev(self):
        if self.paras and self.current > 0:
            self._jump(self.current - 1)

    def select(self, idx: int):
        """Marca um parágrafo sem ler (ou lê, se já estiver lendo)."""
        self._jump(idx)

    def _jump(self, idx: int):
        if self.state in ("lendo", "carregando"):
            self._start(idx)
        else:
            self._halt_audio()
            if self.state == "pausado":
                self._set_state("parado")
            self.current = idx
            self.currentChanged.emit(idx)

    # ----- interno -----
    def _set_state(self, s):
        if s != self.state:
            self.state = s
            self.stateChanged.emit(s)

    def _halt_audio(self):
        self._waiting_key = None
        self._said_gen += 1
        self.player.stop()
        self.player.setSource(QUrl())
        if self.local.state() in (QTextToSpeech.State.Speaking, QTextToSpeech.State.Paused):
            self.local.stop()

    def _chunks(self, idx: int) -> list[str]:
        if idx not in self._chunk_cache:
            self._chunk_cache[idx] = split_chunks(self.paras[idx].text)
        return self._chunk_cache[idx]

    def _upcoming(self, idx: int, chunk: int, n: int):
        """Os próximos n pedaços de texto depois de (idx, chunk)."""
        out = []
        while len(out) < n:
            chunk += 1
            if chunk >= len(self._chunks(idx)):
                idx, chunk = idx + 1, 0
                if idx >= len(self.paras):
                    break
            out.append(self._chunks(idx)[chunk])
        return out

    def _start(self, idx: int):
        self._halt_audio()
        self.current = idx
        self.currentChanged.emit(idx)
        self._play_chunk(0)

    def _play_chunk(self, c: int):
        self.chunk = c
        text = self._chunks(self.current)[c]
        if self.voice[0] == "edge":
            rate = self._edge_rate()
            key = self.synth.key_for(text, self.voice[1], rate)
            # entre trechos já em cache continua "lendo"; vindo de parado/pausado precisa sair dele
            if not self.synth.is_cached(key) or self.state != "lendo":
                self._set_state("carregando")
            self._waiting_key = key
            self.synth.request(text, self.voice[1], rate)
            for t in self._upcoming(self.current, c, self.PREFETCH):
                self.synth.request(t, self.voice[1], rate)
        else:
            self._set_state("lendo")
            voices = self.local_voices()
            if 0 <= self.voice[1] < len(voices):
                self.local.setVoice(voices[self.voice[1]])
            self.local.setRate(max(-1.0, min(1.0, self.speed - 1.0)))
            self._said_gen += 1
            self.local.say(text)

    def _advance(self):
        if self.chunk + 1 < len(self._chunks(self.current)):
            self._play_chunk(self.chunk + 1)
        elif self.current < len(self.paras) - 1:
            self._start(self.current + 1)
        else:
            self.stop()

    def _on_ready(self, key, path):
        if key != self._waiting_key or self.state not in ("carregando", "lendo"):
            return
        self._waiting_key = None
        self.player.setSource(QUrl.fromLocalFile(path))
        if self.use_player_rate:
            self.player.setPlaybackRate(self.speed)
        self.player.play()
        self._set_state("lendo")

    def _on_failed(self, key, err):
        if key != self._waiting_key:
            return
        self._waiting_key = None
        self._set_state("parado")
        self.onlineFailed.emit(err)

    def _on_media_status(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia and self.state == "lendo" \
                and self.voice[0] == "edge":
            self._advance()
        elif status == QMediaPlayer.MediaStatus.InvalidMedia and self.state == "lendo":
            self._advance()

    def _on_local_state(self, st):
        if self.voice[0] != "local" or st != QTextToSpeech.State.Ready:
            return
        gen = self._said_gen

        def check():
            if (self.state == "lendo" and gen == self._said_gen
                    and self.local.state() == QTextToSpeech.State.Ready):
                self._advance()
        QTimer.singleShot(60, check)


# --------------------------------------------------------------------------
# Visualização do PDF
# --------------------------------------------------------------------------

def _html(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("\n", "<br>"))


class PageWidget(QWidget):
    clicked = Signal(int)                         # clique simples num parágrafo
    contextRequested = Signal(int, QPoint)        # botão direito num parágrafo
    highlightContext = Signal(str, QPoint)        # botão direito num sublinhado
    selectionMade = Signal(int, int, int, QPoint)  # página, 1ª palavra, última palavra, posição

    DRAG_START = 5   # px que o mouse precisa andar para virar seleção (e não clique)

    def __init__(self, view: "PdfView", pno: int):
        super().__init__()
        self.view = view
        self.pno = pno
        self.hover = -1
        self.sel: tuple[int, int] | None = None
        self._press: QPointF | None = None
        self._anchor = -1
        self._dragging = False
        self.setMouseTracking(True)
        self.update_size()

    # ----- seleção de texto -----
    def word_at(self, pos: QPointF, nearest=True) -> int:
        z = self.view.zoom
        x, y = pos.x() / z, pos.y() / z
        best, best_d = -1, float("inf")
        for i, (r, *_rest) in enumerate(self.view.words(self.pno)):
            if r.x0 <= x <= r.x1 and r.y0 <= y <= r.y1:
                return i
            if not nearest:
                continue
            dy = 0.0 if r.y0 <= y <= r.y1 else min(abs(y - r.y0), abs(y - r.y1))
            dx = 0.0 if r.x0 <= x <= r.x1 else min(abs(x - r.x0), abs(x - r.x1))
            d = dy * 4 + dx   # prefere palavras da mesma linha
            if d < best_d:
                best, best_d = i, d
        return best

    def highlight_at(self, pos: QPointF) -> str | None:
        z = self.view.zoom
        x, y = pos.x() / z, pos.y() / z
        for hid, rects, _note in self.view.page_highlights(self.pno):
            for r in rects:
                if r.x0 - 1 <= x <= r.x1 + 1 and r.y0 - 1 <= y <= r.y1 + 3:
                    return hid
        return None

    def clear_selection(self):
        if self.sel is not None:
            self.sel = None
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton or self._press is None:
            return
        if self._dragging and self.sel is not None:
            self.selectionMade.emit(self.pno, self.sel[0], self.sel[1],
                                    e.globalPosition().toPoint())
        elif not self._dragging:
            idx = self.para_at(self._press)
            if idx >= 0:
                self.clicked.emit(idx)
        self._press = None
        self._dragging = False

    def update_size(self):
        r = self.view.doc[self.pno].rect
        z = self.view.zoom
        self.setFixedSize(QSize(int(r.width * z), int(r.height * z)))

    def para_at(self, pos: QPointF) -> int:
        z = self.view.zoom
        x, y = pos.x() / z, pos.y() / z
        for idx in self.view.page_paras.get(self.pno, []):
            for r in self.view.paras[idx].rects:
                if r.x0 - 3 <= x <= r.x1 + 3 and r.y0 - 3 <= y <= r.y1 + 3:
                    return idx
        return -1

    def mouseMoveEvent(self, e):
        pos = e.position()
        if self._press is not None and e.buttons() & Qt.LeftButton:
            if not self._dragging and (pos - self._press).manhattanLength() > self.DRAG_START:
                self._dragging = True
                self.hover = -1
            if self._dragging and self._anchor >= 0:
                end = self.word_at(pos)
                if end >= 0:
                    self.sel = (min(self._anchor, end), max(self._anchor, end))
                    self.update()
                self.view.autoscroll(self, pos)
            return
        idx = self.para_at(pos)
        on_word = self.word_at(pos, nearest=False) >= 0
        self.setCursor(Qt.IBeamCursor if on_word else
                       (Qt.PointingHandCursor if idx >= 0 else Qt.ArrowCursor))
        hid = self.highlight_at(pos)
        note = self.view.store_note(hid) if hid else ""
        self.setToolTip(f"<b>Anotação:</b><br>{_html(note)}" if note else "")
        if idx != self.hover:
            self.hover = idx
            self.update()

    def contextMenuEvent(self, e):
        pos = QPointF(e.pos())
        hid = self.highlight_at(pos)
        if hid:
            self.highlightContext.emit(hid, e.globalPos())
            return
        idx = self.para_at(pos)
        if idx >= 0:
            self.contextRequested.emit(idx, e.globalPos())

    def leaveEvent(self, e):
        if self.hover != -1:
            self.hover = -1
            self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.view.clear_selection()
            self._press = e.position()
            self._dragging = False
            self._anchor = self.word_at(self._press)

    def _rect_px(self, r: pymupdf.Rect, pad=4) -> QRectF:
        z = self.view.zoom
        return QRectF((r.x0 - pad) * z, (r.y0 - pad) * z,
                      (r.width + 2 * pad) * z, (r.height + 2 * pad) * z)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pix = self.view.pixmap(self.pno, self.devicePixelRatioF())
        p.drawPixmap(0, 0, pix)
        if self.hover >= 0 and self.hover != self.view.current:
            p.setPen(Qt.NoPen)
            p.setBrush(HOVER_FILL)
            for r in self.view.paras[self.hover].rects:
                p.drawRoundedRect(self._rect_px(r), 4, 4)
        z = self.view.zoom
        marks = self.view.summary_marks.get(self.pno)
        if marks:
            p.setPen(Qt.NoPen)
            p.setBrush(SUMMARY_FILL)
            for r in marks:
                p.drawRoundedRect(QRectF(r.x0 * z - 1, (r.y0 - 0.5) * z,
                                         r.width * z + 2, (r.height + 1) * z), 2, 2)
        self._paint_underlines(p)
        cur = self.view.current
        if cur >= 0 and self.view.paras[cur].page == self.pno:
            p.setPen(QPen(HIGHLIGHT_BORDER, 2))
            p.setBrush(HIGHLIGHT_FILL)
            for r in self.view.paras[cur].rects:
                p.drawRoundedRect(self._rect_px(r), 5, 5)
        ov = self.view.override
        if ov and ov[0] == self.pno:
            p.setPen(QPen(HIGHLIGHT_BORDER, 1.5))
            p.setBrush(HIGHLIGHT_FILL)
            for r in ov[1]:
                p.drawRoundedRect(self._rect_px(r, pad=1.5), 3, 3)
        if self.sel is not None:
            z = self.view.zoom
            p.setPen(Qt.NoPen)
            p.setBrush(SELECTION_FILL)
            for r in self.view.selection_info(self.pno, *self.sel)[1]:
                p.drawRect(QRectF(r.x0 * z, (r.y0 - 0.5) * z, r.width * z, (r.height + 1) * z))
        p.end()

    def _paint_underlines(self, p: QPainter):
        z = self.view.zoom
        pen = QPen(UNDERLINE_COLOR, max(1.5, 1.3 * z))
        pen.setCapStyle(Qt.RoundCap)
        for _hid, rects, note in self.view.page_highlights(self.pno):
            if not rects:
                continue
            p.setPen(pen)
            for r in rects:
                y = (r.y1 + 0.5) * z
                p.drawLine(QPointF(r.x0 * z, y), QPointF(r.x1 * z, y))
            if note:
                # marcador de anotação na margem esquerda, na altura do trecho
                s = max(12.0, 11 * z)
                x = max(2.0, self.view.text_left(self.pno) * z - s - 8)
                box = QRectF(x, rects[0].y0 * z, s, s)
                p.setPen(Qt.NoPen)
                p.setBrush(UNDERLINE_COLOR)
                p.drawRoundedRect(box, 3, 3)
                p.setPen(QColor("white"))
                f = p.font()
                f.setPixelSize(int(s * 0.75))
                f.setBold(True)
                p.setFont(f)
                p.drawText(box, Qt.AlignCenter, "✎")


class PdfView(QScrollArea):
    paragraphClicked = Signal(int)
    paragraphContext = Signal(int, QPoint)
    highlightContext = Signal(str, QPoint)
    selectionMade = Signal(int, int, int, QPoint)
    zoomChanged = Signal(float)
    pageChanged = Signal(int)

    MAX_CACHE = 14

    def __init__(self):
        super().__init__()
        self.doc: pymupdf.Document | None = None
        self.paras: list[Paragraph] = []
        self.page_paras: dict[int, list[int]] = {}
        self.current = -1
        # sublinhados: id -> (página, retângulos das linhas, anotação)
        self.highlights: dict[str, tuple[int, list[pymupdf.Rect], str]] = {}
        self._hl_by_page: dict[int, list[tuple[str, list[pymupdf.Rect], str]]] = {}
        self._words: dict[int, list[tuple]] = {}
        self._text_left: dict[int, float] = {}
        # leitura do resumo: frase sendo lida (página, retângulos) no lugar do parágrafo
        self.override: tuple[int, list[pymupdf.Rect]] | None = None
        # frases do resumo destacadas no PDF: página -> lista de retângulos
        self.summary_marks: dict[int, list[pymupdf.Rect]] = {}
        self.zoom = 1.0
        self.fit_width = True
        self.cache: OrderedDict[tuple, QPixmap] = OrderedDict()
        self.pages: list[PageWidget] = []

        self.setWidgetResizable(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, VIEW_BG)
        self.setPalette(pal)
        self.setBackgroundRole(QPalette.Window)
        self.setFrameShape(QScrollArea.NoFrame)

        self.inner = QWidget()
        self.inner.setAutoFillBackground(True)
        self.inner.setPalette(pal)
        self.lay = QVBoxLayout(self.inner)
        self.lay.setContentsMargins(24, 24, 24, 24)
        self.lay.setSpacing(18)
        self.lay.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        self.setWidget(self.inner)

        self.placeholder = QLabel("Abra um PDF (Ctrl+O) ou arraste o arquivo para cá")
        self.placeholder.setStyleSheet("color:#d0d3d6; font-size:16px; padding:80px;")
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.lay.addWidget(self.placeholder)

        self.verticalScrollBar().valueChanged.connect(self._emit_page)

    def load(self, doc, paras):
        for w in self.pages:
            # tira já do layout: deleteLater sozinho deixa as páginas antigas ocupando espaço
            # até o próximo ciclo, e a rolagem para o PDF novo sai no lugar errado
            self.lay.removeWidget(w)
            w.hide()
            w.deleteLater()
        self.pages = []
        self.cache.clear()
        self.doc, self.paras = doc, paras
        self.page_paras = {}
        for i, para in enumerate(paras):
            self.page_paras.setdefault(para.page, []).append(i)
        self.current = -1
        self.highlights, self._hl_by_page = {}, {}
        self._words, self._text_left = {}, {}
        self.override, self.summary_marks = None, {}
        self.placeholder.hide()
        if self.fit_width:
            self.zoom = self._fit_zoom()
        for pno in range(len(doc)):
            w = PageWidget(self, pno)
            w.clicked.connect(self.paragraphClicked)
            w.contextRequested.connect(self.paragraphContext)
            w.highlightContext.connect(self.highlightContext)
            w.selectionMade.connect(self.selectionMade)
            self.lay.addWidget(w, 0, Qt.AlignHCenter)
            self.pages.append(w)
        self.zoomChanged.emit(self.zoom)
        self.verticalScrollBar().setValue(0)

    def _fit_zoom(self) -> float:
        if not self.doc:
            return 1.0
        w = max(self.doc[i].rect.width for i in range(min(len(self.doc), 5)))
        avail = self.viewport().width() - 48 - self.verticalScrollBar().sizeHint().width()
        return max(0.3, min(4.0, avail / w))

    def set_zoom(self, z: float, fit=False):
        if not self.doc:
            return
        self.fit_width = fit
        z = max(0.3, min(5.0, z))
        if abs(z - self.zoom) < 1e-3:
            return
        sb = self.verticalScrollBar()
        frac = sb.value() / max(1, sb.maximum())
        self.zoom = z
        self.cache.clear()
        for w in self.pages:
            w.update_size()
        self.inner.adjustSize()
        QTimer.singleShot(0, lambda: sb.setValue(int(frac * sb.maximum())))
        self.zoomChanged.emit(z)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.fit_width and self.doc:
            QTimer.singleShot(0, lambda: self.set_zoom(self._fit_zoom(), fit=True))

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            step = 1.1 if e.angleDelta().y() > 0 else 1 / 1.1
            self.set_zoom(self.zoom * step)
            e.accept()
        else:
            super().wheelEvent(e)

    def pixmap(self, pno: int, dpr: float) -> QPixmap:
        key = (pno, round(self.zoom, 4), dpr)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        scale = self.zoom * dpr
        pm = self.doc[pno].get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        img = QImage(pm.samples, pm.width, pm.height, pm.stride, QImage.Format_RGB888).copy()
        pix = QPixmap.fromImage(img)
        pix.setDevicePixelRatio(dpr)
        self.cache[key] = pix
        while len(self.cache) > self.MAX_CACHE:
            self.cache.popitem(last=False)
        return pix

    def set_current(self, idx: int, scroll=True):
        old = self.current
        self.current = idx
        for i in (old, idx):
            if 0 <= i < len(self.paras):
                self.pages[self.paras[i].page].update()
        if scroll:
            self.scroll_to(idx)

    def scroll_to(self, idx: int):
        """Rola até o parágrafo, se ele não estiver visível."""
        if not 0 <= idx < len(self.paras):
            return
        self.lay.activate()
        para = self.paras[idx]
        w = self.pages[para.page]
        r = para.rect
        top = w.y() + int(r.y0 * self.zoom)
        bottom = w.y() + int(r.y1 * self.zoom)
        sb = self.verticalScrollBar()
        vh = self.viewport().height()
        if top < sb.value() + 40 or bottom > sb.value() + vh - 40:
            sb.setValue(max(0, top - int(vh * 0.25)))

    def scroll_to_rect(self, pno: int, r: pymupdf.Rect):
        if not 0 <= pno < len(self.pages):
            return
        self.lay.activate()   # garante posições atualizadas logo depois de abrir o PDF
        w = self.pages[pno]
        top = w.y() + int(r.y0 * self.zoom)
        bottom = w.y() + int(r.y1 * self.zoom)
        sb = self.verticalScrollBar()
        vh = self.viewport().height()
        if top < sb.value() + 40 or bottom > sb.value() + vh - 40:
            sb.setValue(max(0, top - int(vh * 0.3)))

    # ----- palavras e seleção -----
    def words(self, pno: int) -> list[tuple]:
        """Palavras da página em ordem de leitura: (retângulo, texto, bloco, linha)."""
        if pno not in self._words:
            ws = self.doc[pno].get_text("words", sort=False)
            self._words[pno] = [(pymupdf.Rect(w[:4]), w[4], w[5], w[6]) for w in ws]
        return self._words[pno]

    def selection_info(self, pno: int, i0: int, i1: int) -> tuple[str, list[pymupdf.Rect]]:
        """Texto e retângulos (um por linha visual) das palavras i0..i1."""
        ws = self.words(pno)[i0:i1 + 1]
        lines: list[tuple[tuple, pymupdf.Rect, list[str]]] = []
        for r, t, b, ln in ws:
            if lines and lines[-1][0] == (b, ln):
                lines[-1] = (lines[-1][0], lines[-1][1] | r, lines[-1][2] + [t])
            else:
                lines.append(((b, ln), pymupdf.Rect(r), [t]))
        text = _join_lines([" ".join(ts) for _, _, ts in lines])
        return text, _visual_lines([r for _, r, _ in lines])

    def clear_selection(self):
        for w in self.pages:
            w.clear_selection()

    def autoscroll(self, w: QWidget, pos: QPointF):
        """Rola a tela quando a seleção chega perto da borda."""
        y = w.mapTo(self.viewport(), pos.toPoint()).y()
        sb = self.verticalScrollBar()
        if y < 30:
            sb.setValue(sb.value() - 18)
        elif y > self.viewport().height() - 30:
            sb.setValue(sb.value() + 18)

    def text_left(self, pno: int) -> float:
        if pno not in self._text_left:
            xs = [self.paras[i].rect.x0 for i in self.page_paras.get(pno, [])]
            self._text_left[pno] = min(xs) if xs else 40.0
        return self._text_left[pno]

    # ----- sublinhados -----
    def set_highlights(self, hl: dict[str, tuple[int, list[pymupdf.Rect], str]]):
        changed = {v[0] for v in self.highlights.values()} | {v[0] for v in hl.values()}
        self.highlights = dict(hl)
        self._hl_by_page = {}
        for hid, (pno, rects, note) in hl.items():
            self._hl_by_page.setdefault(pno, []).append((hid, rects, note))
        for pno in changed:
            if 0 <= pno < len(self.pages):
                self.pages[pno].update()

    def set_reading_override(self, pno: int | None, rects: list[pymupdf.Rect] | None = None):
        """Marca em amarelo uma frase (leitura do resumo) em vez de um parágrafo."""
        old = self.override[0] if self.override else None
        self.override = (pno, rects or []) if pno is not None else None
        for p in {old, pno}:
            if p is not None and 0 <= p < len(self.pages):
                self.pages[p].update()
        if self.override and rects:
            self.scroll_to_rect(pno, rects[0])

    def set_summary_marks(self, marks: dict[int, list[pymupdf.Rect]]):
        pages = set(self.summary_marks) | set(marks)
        self.summary_marks = marks
        for p in pages:
            if 0 <= p < len(self.pages):
                self.pages[p].update()

    def page_highlights(self, pno: int):
        return self._hl_by_page.get(pno, [])

    def store_note(self, hid: str) -> str:
        return self.highlights.get(hid, (0, [], ""))[2]

    def current_page(self) -> int:
        if not self.pages:
            return 0
        mid = self.verticalScrollBar().value() + self.viewport().height() // 3
        for w in self.pages:
            if w.y() + w.height() + 9 >= mid:
                return w.pno
        return self.pages[-1].pno

    def go_to_page(self, pno: int):
        if 0 <= pno < len(self.pages):
            self.verticalScrollBar().setValue(self.pages[pno].y() - 12)

    def _emit_page(self, *_):
        self.pageChanged.emit(self.current_page())


# --------------------------------------------------------------------------
# Aba "Sublinhados": lista dos parágrafos sublinhados + editor de anotação
# --------------------------------------------------------------------------

class HighlightsPanel(QWidget):
    # todos levam o id do sublinhado
    jumpRequested = Signal(str)
    readRequested = Signal(str)
    removeRequested = Signal(str)
    noteEdited = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.cur_id = ""
        self._cur_item: QListWidgetItem | None = None
        self._no_jump = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        self.empty = QLabel("Nada sublinhado ainda.\n\n"
                            "Selecione um trecho do PDF (clique e arraste) "
                            "e escolha “Sublinhar”.")
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setStyleSheet(f"color: {MUTED_TEXT}; padding: 24px;")
        lay.addWidget(self.empty)

        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.setTextElideMode(Qt.ElideNone)
        self.list.setSpacing(2)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.setStyleSheet("QListWidget::item { padding: 6px 4px; }")
        self.list.currentItemChanged.connect(self._on_select)
        self.list.itemDoubleClicked.connect(lambda it: self.focus_note())
        lay.addWidget(self.list, 3)

        self.detail = QWidget()
        dl = QVBoxLayout(self.detail)
        dl.setContentsMargins(0, 4, 0, 0)
        dl.setSpacing(4)
        self.page_lbl = QLabel()
        self.page_lbl.setStyleSheet("font-weight: 600;")
        dl.addWidget(self.page_lbl)
        self.quote = QPlainTextEdit()
        self.quote.setReadOnly(True)
        self.quote.setMaximumHeight(120)
        self.quote.setStyleSheet(
            f"QPlainTextEdit {{ border: none; border-left: 3px solid {UNDERLINE_COLOR.name()};"
            " padding-left: 6px; font-style: italic; }")
        dl.addWidget(self.quote)
        note_lbl = QLabel("Anotação")
        note_lbl.setStyleSheet("font-weight: 600; margin-top: 4px;")
        dl.addWidget(note_lbl)
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText("Escreva sua anotação sobre este trecho… (salva sozinha)")
        self.note.textChanged.connect(lambda: self._debounce.start())
        dl.addWidget(self.note, 2)

        row = QHBoxLayout()
        b_go = QPushButton("Ir ao trecho")
        b_go.clicked.connect(lambda: self.cur_id and self.jumpRequested.emit(self.cur_id))
        b_read = QPushButton("Ler daqui")
        b_read.clicked.connect(lambda: self.cur_id and self.readRequested.emit(self.cur_id))
        b_del = QPushButton("Remover sublinhado")
        b_del.clicked.connect(lambda: self.cur_id and self.removeRequested.emit(self.cur_id))
        for b in (b_go, b_read, b_del):
            row.addWidget(b)
        dl.addLayout(row)
        lay.addWidget(self.detail, 2)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(400)
        self._debounce.timeout.connect(self._emit_note)
        self.set_items([])

    @staticmethod
    def _item_text(page: int, text: str, note: str) -> str:
        # com anotação, a lista mostra só a anotação; o parágrafo aparece no detalhe abaixo
        if note.strip():
            n = " ".join(note.split())
            return f"Pág. {page}  ·  ✎ " + (n if len(n) <= 220 else n[:217].rstrip() + "…")
        excerpt = text if len(text) <= 150 else text[:147].rstrip() + "…"
        return f"Pág. {page}  ·  {excerpt}"

    def set_items(self, entries: list[tuple[str, int, str, str]]):
        """entries: (id do sublinhado, página, texto, anotação), já em ordem."""
        self._flush()
        keep = self.cur_id
        self.list.blockSignals(True)
        self.list.clear()
        sel_row = -1
        for row, (idx, page, text, note) in enumerate(entries):
            it = QListWidgetItem(self._item_text(page, text, note))
            it.setData(Qt.UserRole, (idx, page, text, note))
            it.setToolTip(text if len(text) < 1200 else text[:1200] + "…")
            self.list.addItem(it)
            if idx == keep:
                sel_row = row
        self.list.blockSignals(False)
        self._cur_item = None
        has = bool(entries)
        self.empty.setVisible(not has)
        self.list.setVisible(has)
        if sel_row >= 0:
            self._no_jump = True
            self.list.setCurrentRow(sel_row)
            self._no_jump = False
        else:
            self.cur_id = ""
            self.detail.setVisible(False)

    def select_id(self, hid: str):
        for row in range(self.list.count()):
            if self.list.item(row).data(Qt.UserRole)[0] == hid:
                self.list.setCurrentRow(row)
                self.list.scrollToItem(self.list.item(row))
                return

    def focus_note(self):
        if self.detail.isVisible():
            self.note.setFocus()
            self.note.moveCursor(self.note.textCursor().MoveOperation.End)

    def _on_select(self, it, _prev=None):
        self._flush()
        self._cur_item = it
        if it is None:
            self.cur_id = ""
            self.detail.setVisible(False)
            return
        idx, page, text, note = it.data(Qt.UserRole)
        self.cur_id = idx
        self.detail.setVisible(True)
        self.page_lbl.setText(f"Página {page}")
        self.quote.setPlainText(text)
        self.note.blockSignals(True)
        self.note.setPlainText(note)
        self.note.blockSignals(False)
        if not self._no_jump:
            self.jumpRequested.emit(idx)

    def _flush(self):
        if self._debounce.isActive():
            self._debounce.stop()
            self._emit_note()

    def _emit_note(self):
        if not self.cur_id:
            return
        text = self.note.toPlainText().strip("\n")
        it = self._cur_item
        if it is not None:
            idx, page, quote, _ = it.data(Qt.UserRole)
            it.setData(Qt.UserRole, (idx, page, quote, text))
            it.setText(self._item_text(page, quote, text))
        self.noteEdited.emit(self.cur_id, text)


# --------------------------------------------------------------------------
# Aba "Resumo": frases principais do PDF (resumo extrativo, sem IA)
# --------------------------------------------------------------------------

class SummaryPanel(QWidget):
    sizeChanged = Signal(str)
    listenRequested = Signal(int)          # posição da frase no resumo
    copyRequested = Signal()
    marksToggled = Signal(bool)
    jumpRequested = Signal(int)
    contextRequested = Signal(int, QPoint)

    SIZE_LABELS = [("curto", "curto"), ("medio", "médio"), ("longo", "longo")]

    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        row = QHBoxLayout()
        row.addWidget(QLabel("Tamanho:"))
        self.size_group = QButtonGroup(self)
        self.radios: dict[str, QRadioButton] = {}
        for key, label in self.SIZE_LABELS:
            rb = QRadioButton(label)
            self.radios[key] = rb
            self.size_group.addButton(rb)
            row.addWidget(rb)
            rb.toggled.connect(lambda on, k=key: on and self.sizeChanged.emit(k))
        row.addStretch(1)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        self.b_listen = QPushButton("▶  Ouvir resumo")
        self.b_listen.clicked.connect(lambda: self.listenRequested.emit(0))
        b_copy = QPushButton("Copiar")
        b_copy.clicked.connect(self.copyRequested)
        row2.addWidget(self.b_listen, 2)
        row2.addWidget(b_copy, 1)
        lay.addLayout(row2)

        self.chk = QCheckBox("Destacar frases no PDF")
        self.chk.toggled.connect(self.marksToggled)
        lay.addWidget(self.chk)

        self.info = QLabel("")
        self.info.setStyleSheet(f"color: {MUTED_TEXT};")
        lay.addWidget(self.info)

        self.msg = QLabel("Abra um PDF para ver o resumo.")
        self.msg.setWordWrap(True)
        self.msg.setAlignment(Qt.AlignCenter)
        self.msg.setStyleSheet(f"color: {MUTED_TEXT}; padding: 24px;")
        lay.addWidget(self.msg)

        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.setTextElideMode(Qt.ElideNone)
        self.list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.list.setStyleSheet("QListWidget::item { padding: 4px 2px; }")
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.itemClicked.connect(self._on_click)
        self.list.itemDoubleClicked.connect(self._on_double)
        self.list.customContextMenuRequested.connect(self._on_menu)
        lay.addWidget(self.list, 1)
        self.list.hide()
        self._items: list[QListWidgetItem] = []

    def set_size(self, size: str):
        rb = self.radios.get(size)
        if rb and not rb.isChecked():
            rb.blockSignals(True)
            rb.setChecked(True)
            rb.blockSignals(False)

    def show_message(self, text: str):
        self.msg.setText(text)
        self.msg.show()
        self.list.hide()
        self.info.setText("")

    def set_sentences(self, sents: list[tuple[int, str]], total: int):
        """sents: (página começando em 0, texto) na ordem do documento."""
        self.list.clear()
        self._items = []
        if not sents:
            self.show_message("Não encontrei frases suficientes para resumir este PDF.")
            return
        bold = QFont(self.font())
        bold.setBold(True)
        last_page = None
        words = 0
        for pos, (page, text) in enumerate(sents):
            if page != last_page:
                h = QListWidgetItem(f"Pág. {page + 1}")
                h.setFont(bold)
                h.setFlags(Qt.ItemIsEnabled)
                self.list.addItem(h)
                last_page = page
            it = QListWidgetItem(f"•  {text}")
            it.setData(Qt.UserRole, pos)
            self.list.addItem(it)
            self._items.append(it)
            words += len(text.split())
        minutes = max(1, round(words / 150))
        self.info.setText(f"{len(sents)} frases de {total} · uns {minutes} min ouvindo")
        self.msg.hide()
        self.list.show()

    def select_pos(self, pos: int):
        if 0 <= pos < len(self._items):
            it = self._items[pos]
            self.list.setCurrentItem(it)
            self.list.scrollToItem(it)

    def _pos_of(self, it) -> int:
        d = it.data(Qt.UserRole) if it else None
        return d if isinstance(d, int) else -1

    def _on_click(self, it):
        pos = self._pos_of(it)
        if pos >= 0:
            self.jumpRequested.emit(pos)

    def _on_double(self, it):
        pos = self._pos_of(it)
        if pos >= 0:
            self.listenRequested.emit(pos)

    def _on_menu(self, p):
        pos = self._pos_of(self.list.itemAt(p))
        if pos >= 0:
            self.contextRequested.emit(pos, self.list.viewport().mapToGlobal(p))


# --------------------------------------------------------------------------
# Janela principal
# --------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(1200, 900)
        self.setAcceptDrops(True)
        # nome interno antigo mantido de propósito: assim voz, velocidade e posições salvas continuam
        self.settings = QSettings("LeitorPDF", "LeitorPDF")
        self.doc = None
        self.path: str | None = None

        self.reader = Reader()
        self.view = PdfView()
        self.setCentralWidget(self.view)

        # aba lateral "Sublinhados"
        self.store = AnnotationStore()
        self.panel = HighlightsPanel()
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self.panel, "Sublinhados")
        self.dock = QDockWidget("Sublinhados", self)
        self.dock.setObjectName("painel_sublinhados")
        self.dock.setWidget(self.tabs)
        self.dock.setTitleBarWidget(QWidget())
        self.dock.setFeatures(QDockWidget.DockWidgetClosable)
        self.dock.setMinimumWidth(300)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.dock)
        self.resizeDocks([self.dock], [360], Qt.Horizontal)
        self.panel.jumpRequested.connect(self._jump_to_highlight)
        self.panel.readRequested.connect(self._read_highlight)
        self.panel.removeRequested.connect(self._remove_mark)
        self.panel.noteEdited.connect(self._on_note_edited)
        self.view.paragraphContext.connect(self._on_para_context)
        self.view.highlightContext.connect(self._on_highlight_context)
        self.view.selectionMade.connect(self._on_selection)

        # aba "Resumo"
        self.paras: list[Paragraph] = []        # parágrafos do PDF aberto
        self.sum_data: dict | None = None       # resultado do resumo (ou do arquivo salvo)
        self.sum_paras: list[Paragraph] = []    # frases do resumo, no formato que o leitor usa
        self.mode = "doc"                       # "doc" = lendo o PDF; "resumo" = ouvindo o resumo
        self._doc_pos = -1                      # onde estava a leitura do PDF antes do resumo
        self.summary = SummaryPanel()
        self.tabs.addTab(self.summary, "Resumo")
        self.summary.set_size(self.settings.value("resumo_tamanho", "medio"))
        self.summary.chk.setChecked(self.settings.value("resumo_destacar", "false") == "true")
        self.summary.sizeChanged.connect(self._on_summary_size)
        self.summary.listenRequested.connect(self._listen_summary)
        self.summary.copyRequested.connect(self._copy_summary)
        self.summary.marksToggled.connect(self._on_summary_marks)
        self.summary.jumpRequested.connect(self._jump_to_sentence)
        self.summary.contextRequested.connect(self._on_summary_context)
        self.tabs.currentChanged.connect(self._on_tab)

        self._build_toolbar()
        self.status = self.statusBar()
        self.status_lbl = QLabel("")
        self.status.addWidget(self.status_lbl, 1)
        self.dock.setVisible(self.settings.value("painel", "true") == "true")

        self.reader.currentChanged.connect(self._on_current)
        self.reader.stateChanged.connect(self._on_state)
        self.reader.onlineFailed.connect(self._on_online_failed)
        self.view.paragraphClicked.connect(self._on_para_clicked)
        self.view.zoomChanged.connect(lambda z: self.zoom_lbl.setText(f"{round(z * 100)}%"))
        self.view.pageChanged.connect(self._on_page)

        self._restore_prefs()
        self._on_state("parado")

    # ----- interface -----
    def _build_toolbar(self):
        tb = QToolBar("Controles")
        tb.setMovable(False)
        tb.setIconSize(QSize(22, 22))
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(tb)
        st = self.style()

        a_open = QAction(st.standardIcon(QStyle.SP_DialogOpenButton), "Abrir PDF", self)
        a_open.setShortcut(QKeySequence.Open)
        a_open.triggered.connect(self.open_dialog)
        tb.addAction(a_open)

        a_panel = self.dock.toggleViewAction()
        a_panel.setText("Sublinhados")
        a_panel.setToolTip("Mostrar/ocultar a aba de sublinhados (Ctrl+B)")
        a_panel.setShortcut(QKeySequence("Ctrl+B"))
        a_panel.setIcon(st.standardIcon(QStyle.SP_FileDialogDetailedView))
        tb.addAction(a_panel)

        a_mark = QAction("Sublinhar o parágrafo atual", self)
        a_mark.setShortcut(QKeySequence("Ctrl+U"))
        a_mark.triggered.connect(lambda: self.reader.current >= 0
                                 and self._mark_paragraph(self.reader.current))
        self.addAction(a_mark)
        tb.addSeparator()

        self.a_prev = QAction(st.standardIcon(QStyle.SP_MediaSkipBackward), "", self)
        self.a_prev.setToolTip("Parágrafo anterior (←)")
        self.a_prev.setShortcut(Qt.Key_Left)
        self.a_prev.triggered.connect(self.reader.prev)
        tb.addAction(self.a_prev)

        self.a_play = QAction(st.standardIcon(QStyle.SP_MediaPlay), "Ler", self)
        self.a_play.setToolTip("Ler / pausar (Espaço)")
        self.a_play.setShortcut(Qt.Key_Space)
        self.a_play.triggered.connect(self.reader.toggle)
        tb.addAction(self.a_play)

        self.a_stop = QAction(st.standardIcon(QStyle.SP_MediaStop), "", self)
        self.a_stop.setToolTip("Parar")
        self.a_stop.triggered.connect(self.reader.stop)
        tb.addAction(self.a_stop)

        self.a_next = QAction(st.standardIcon(QStyle.SP_MediaSkipForward), "", self)
        self.a_next.setToolTip("Próximo parágrafo (→)")
        self.a_next.setShortcut(Qt.Key_Right)
        self.a_next.triggered.connect(self.reader.next)
        tb.addAction(self.a_next)
        tb.addSeparator()

        tb.addWidget(QLabel(" Voz: "))
        self.voice_cb = QComboBox()
        self.voice_cb.setMinimumWidth(250)
        for vid, label in EDGE_VOICES:
            self.voice_cb.addItem(label, ("edge", vid))
        self.voice_cb.insertSeparator(self.voice_cb.count())
        for i, v in enumerate(self.reader.local_voices()):
            self.voice_cb.addItem(f"{v.name()} (Windows, offline)", ("local", i))
        self.voice_cb.currentIndexChanged.connect(self._on_voice)
        tb.addWidget(self.voice_cb)

        tb.addWidget(QLabel("   Velocidade: "))
        self.speed_sl = QSlider(Qt.Horizontal)
        self.speed_sl.setRange(5, 25)   # 0.5x a 2.5x
        self.speed_sl.setValue(10)
        self.speed_sl.setFixedWidth(120)
        self.speed_sl.setPageStep(1)
        self.speed_sl.valueChanged.connect(self._on_speed)
        tb.addWidget(self.speed_sl)
        self.speed_lbl = QLabel("1.0x")
        self.speed_lbl.setMinimumWidth(40)
        tb.addWidget(self.speed_lbl)
        tb.addSeparator()

        a_zout = QAction("−", self)
        a_zout.setToolTip("Diminuir zoom (Ctrl -)")
        a_zout.setShortcut(QKeySequence.ZoomOut)
        a_zout.triggered.connect(lambda: self.view.set_zoom(self.view.zoom / 1.15))
        tb.addAction(a_zout)
        self.zoom_lbl = QLabel("100%")
        self.zoom_lbl.setMinimumWidth(44)
        self.zoom_lbl.setAlignment(Qt.AlignCenter)
        tb.addWidget(self.zoom_lbl)
        a_zin = QAction("+", self)
        a_zin.setToolTip("Aumentar zoom (Ctrl +)")
        a_zin.setShortcuts([QKeySequence.ZoomIn, QKeySequence("Ctrl+=")])
        a_zin.triggered.connect(lambda: self.view.set_zoom(self.view.zoom * 1.15))
        tb.addAction(a_zin)
        a_fit = QAction("Ajustar à largura", self)
        a_fit.triggered.connect(lambda: self.view.set_zoom(self.view._fit_zoom(), fit=True))
        tb.addAction(a_fit)
        tb.addSeparator()

        self.page_lbl = QLabel("")
        tb.addWidget(self.page_lbl)

    def _restore_prefs(self):
        voice = self.settings.value("voice", "")
        for i in range(self.voice_cb.count()):
            d = self.voice_cb.itemData(i)
            if d and f"{d[0]}:{d[1]}" == voice:
                self.voice_cb.setCurrentIndex(i)
                break
        self._on_voice(self.voice_cb.currentIndex())
        self.speed_sl.setValue(int(self.settings.value("speed", 10)))
        self._on_speed(self.speed_sl.value())

    # ----- arquivos -----
    def open_dialog(self):
        start = os.path.dirname(self.settings.value("last_file", "")) or str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Abrir PDF", start, "PDF (*.pdf)")
        if path:
            self.open_file(path)

    def open_file(self, path: str):
        try:
            doc = pymupdf.open(path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, APP_NAME, f"Não consegui abrir o arquivo:\n{e}")
            return
        if doc.needs_pass:
            QMessageBox.warning(self, APP_NAME, "Esse PDF tem senha; ainda não sei abrir PDFs protegidos.")
            return
        self.panel._flush()   # salva a anotação que estava sendo digitada
        self.reader.stop()
        self._save_position()
        self.mode, self._doc_pos = "doc", -1
        self.sum_data, self.sum_paras = None, []
        self.status_lbl.setText("Lendo a estrutura do PDF…")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            paras = extract_paragraphs(doc)
        finally:
            QApplication.restoreOverrideCursor()
        self.doc, self.path, self.paras = doc, path, paras
        self.reader.set_paragraphs(paras)
        self.view.load(doc, paras)
        self.panel.cur_id = ""
        try:
            self.store.load(path, paras)
        except OSError as e:
            QMessageBox.warning(self, APP_NAME, f"Não consegui carregar as anotações:\n{e}")
        self._refresh_marks()
        self.summary.show_message("O resumo é gerado quando você abre esta aba.")
        if self.tabs.currentWidget() is self.summary and self.dock.isVisible():
            QTimer.singleShot(0, self._ensure_summary)
        self.setWindowTitle(f"{Path(path).name} — {APP_NAME}")
        self.settings.setValue("last_file", path)
        self._on_page(0)
        if not paras:
            self.status_lbl.setText("Nenhum texto encontrado.")
            QMessageBox.information(
                self, APP_NAME,
                "Esse PDF parece ser só imagem (escaneado), então não há texto para ler em voz alta.\n"
                "Você ainda pode lê-lo normalmente.")
            return
        saved = self.settings.value(self._pos_key(), None)
        if saved is not None and 0 <= int(saved) < len(paras):
            self.reader.select(int(saved))
            self.status_lbl.setText(
                f"{len(paras)} parágrafos · continuando de onde você parou (página {paras[int(saved)].page + 1})")
        else:
            self.status_lbl.setText(f"{len(paras)} parágrafos encontrados · aperte Ler ou clique num parágrafo")

    def _pos_key(self):
        return "pos/" + hashlib.sha1((self.path or "").lower().encode()).hexdigest()

    def _save_position(self):
        pos = self._doc_pos if self.mode == "resumo" else self.reader.current
        if self.path and pos >= 0:
            self.settings.setValue(self._pos_key(), pos)

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls() and any(
                u.toLocalFile().lower().endswith(".pdf") for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e):
        for u in e.mimeData().urls():
            if u.toLocalFile().lower().endswith(".pdf"):
                self.open_file(u.toLocalFile())
                break

    def closeEvent(self, e):
        self.panel._flush()
        self._save_position()
        self.settings.setValue("painel", "true" if self.dock.isVisible() else "false")
        self.reader.stop()
        super().closeEvent(e)

    # ----- sublinhados e anotações -----
    def _hl_rects(self, item: dict) -> list[pymupdf.Rect]:
        return [pymupdf.Rect(r) for r in item.get("retangulos", [])]

    def _refresh_marks(self, rebuild_list=True):
        hl = {}
        order = []
        for hid, item in self.store.items.items():
            pno = int(item.get("pagina", 1)) - 1
            rects = self._hl_rects(item)
            hl[hid] = (pno, rects, item.get("nota", ""))
            first = rects[0] if rects else pymupdf.Rect(0, 0, 0, 0)
            order.append(((pno, round(first.y0), first.x0), hid))
        order.sort()
        entries = [(hid, hl[hid][0] + 1, self.store.items[hid].get("texto", ""), hl[hid][2])
                   for _, hid in order]
        self.view.set_highlights(hl)
        if rebuild_list:
            self.panel.set_items(entries)
        self.tabs.setTabText(0, f"Sublinhados ({len(entries)})" if entries else "Sublinhados")

    def _para_for(self, pno: int, r: pymupdf.Rect) -> int:
        """Parágrafo que contém (ou fica mais perto de) um trecho da página."""
        cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        best, best_d = -1, float("inf")
        for idx in self.view.page_paras.get(pno, []):
            for pr in self.paras[idx].rects:
                if pr.x0 - 3 <= cx <= pr.x1 + 3 and pr.y0 - 3 <= cy <= pr.y1 + 3:
                    return idx
                d = abs(cy - (pr.y0 + pr.y1) / 2)
                if d < best_d:
                    best, best_d = idx, d
        return best

    def _read_from(self, pno: int, rects: list[pymupdf.Rect]):
        idx = self._para_for(pno, rects[0]) if rects else -1
        if idx >= 0:
            self._read_doc(idx)

    def _on_selection(self, pno: int, i0: int, i1: int, pos):
        """Soltou o mouse depois de selecionar: mostra as opções."""
        text, rects = self.view.selection_info(pno, i0, i1)
        if not text:
            self.view.clear_selection()
            return
        menu = QMenu(self)
        a_mark = menu.addAction("Sublinhar")
        a_note = menu.addAction("Sublinhar e anotar…")
        menu.addSeparator()
        a_read = menu.addAction("Ler a partir daqui")
        a_copy = menu.addAction("Copiar")
        chosen = menu.exec(pos + QPoint(8, 8))
        self.view.clear_selection()
        if chosen is a_mark:
            self.store.add(pno, text, rects)
            self._refresh_marks()
            self.status_lbl.setText(f"Trecho sublinhado (página {pno + 1}).")
        elif chosen is a_note:
            hid = self.store.add(pno, text, rects)
            self._refresh_marks()
            self._open_note(hid)
        elif chosen is a_read:
            self._read_from(pno, rects)
        elif chosen is a_copy:
            QApplication.clipboard().setText(text)
            self.status_lbl.setText("Texto copiado.")

    def _on_highlight_context(self, hid: str, pos):
        """Botão direito em cima de um trecho já sublinhado."""
        item = self.store.items.get(hid)
        if not item:
            return
        menu = QMenu(self)
        a_note = menu.addAction("Editar anotação…" if item.get("nota") else "Adicionar anotação…")
        a_del = menu.addAction("Remover sublinhado")
        menu.addSeparator()
        a_read = menu.addAction("Ler a partir daqui")
        a_copy = menu.addAction("Copiar texto sublinhado")
        chosen = menu.exec(pos)
        if chosen is a_note:
            self._open_note(hid)
        elif chosen is a_del:
            self._remove_mark(hid)
        elif chosen is a_read:
            self._read_from(int(item["pagina"]) - 1, self._hl_rects(item))
        elif chosen is a_copy:
            QApplication.clipboard().setText(item.get("texto", ""))
            self.status_lbl.setText("Texto copiado.")

    def _on_para_context(self, idx: int, pos):
        """Botão direito num parágrafo fora de um sublinhado."""
        para = self.paras[idx]
        menu = QMenu(self)
        a_read = menu.addAction("Ler a partir daqui")
        a_copy = menu.addAction("Copiar texto do parágrafo")
        menu.addSeparator()
        hint = menu.addAction("Para sublinhar, selecione o texto (clique e arraste)")
        hint.setEnabled(False)
        chosen = menu.exec(pos)
        if chosen is a_read:
            self._read_doc(idx)
        elif chosen is a_copy:
            QApplication.clipboard().setText(para.text)
            self.status_lbl.setText("Texto do parágrafo copiado.")

    def _mark_paragraph(self, idx: int):
        """Ctrl+U: sublinha o parágrafo inteiro que está sendo lido."""
        para = self.reader.paras[idx]
        self.store.add(para.page, para.text, para.lines or para.rects)
        self._refresh_marks()
        self.status_lbl.setText(f"Parágrafo sublinhado (página {para.page + 1}).")

    def _open_note(self, hid: str):
        self.dock.show()
        self.panel.select_id(hid)
        QTimer.singleShot(0, self.panel.focus_note)

    def _jump_to_highlight(self, hid: str):
        item = self.store.items.get(hid)
        rects = self._hl_rects(item) if item else []
        if rects:
            self.view.scroll_to_rect(int(item["pagina"]) - 1, rects[0])

    def _read_highlight(self, hid: str):
        item = self.store.items.get(hid)
        if item:
            self._read_from(int(item["pagina"]) - 1, self._hl_rects(item))

    def _remove_mark(self, hid: str):
        self.panel._flush()
        if self.store.note(hid):
            ok = QMessageBox.question(
                self, APP_NAME,
                "Este trecho tem uma anotação. Remover o sublinhado apaga a anotação também.\n\n"
                "Remover mesmo assim?")
            if ok != QMessageBox.Yes:
                return
        self.store.remove(hid)
        self._refresh_marks()
        self.status_lbl.setText("Sublinhado removido.")

    def _on_note_edited(self, hid: str, text: str):
        if hid in self.store.items:
            self.store.set_note(hid, text)
            self._refresh_marks(rebuild_list=False)

    # ----- eventos -----
    def _on_para_clicked(self, idx):
        if self.mode == "resumo" or self.reader.state in ("pausado", "parado"):
            self._read_doc(idx)
        else:
            self.reader.select(idx)

    def _read_doc(self, idx: int):
        """Lê o PDF a partir de um parágrafo (saindo da leitura do resumo, se for o caso)."""
        self._exit_summary_mode()
        self.reader.play_from(idx)

    def _on_current(self, idx):
        if self.mode == "resumo":
            if 0 <= idx < len(self.sum_paras):
                s = self.sum_paras[idx]
                self.view.set_reading_override(s.page, s.rects)
                self.summary.select_pos(idx)
        else:
            self.view.set_current(idx)
        if 0 <= idx < len(self.reader.paras):
            self._update_status()

    def _update_status(self):
        idx = self.reader.current
        if idx < 0 or idx >= len(self.reader.paras):
            return
        para = self.reader.paras[idx]
        states = {"lendo": "Lendo", "carregando": "Gerando a voz…", "pausado": "Pausado",
                  "parado": "Parado"}
        what = "frase do resumo" if self.mode == "resumo" else "parágrafo"
        self.status_lbl.setText(
            f"{states[self.reader.state]} · {what} {idx + 1} de {len(self.reader.paras)}"
            f" · página {para.page + 1}")

    # ----- resumo -----
    def _summary_file(self) -> Path | None:
        f = self.store.file
        return f.with_name(f.stem + ".resumo.json") if f else None

    def _on_tab(self, i):
        if self.tabs.widget(i) is self.summary:
            self._ensure_summary()

    def _ensure_summary(self):
        if not self.doc or self.sum_data is not None:
            return
        if not self.paras:
            self.summary.show_message("Este PDF não tem texto para resumir.")
            return
        f = self._summary_file()
        if f and f.exists():
            try:
                data = json.loads(f.read_text("utf-8"))
                if data.get("versao") == resumo.ALGO_VERSION:
                    self.sum_data = data
            except (OSError, ValueError):
                pass
        if self.sum_data is None:
            self.summary.show_message("Gerando o resumo…")
            self.status_lbl.setText("Gerando o resumo…")
            QApplication.setOverrideCursor(Qt.WaitCursor)
            QApplication.processEvents()
            t0 = datetime.now()

            def progress(n, total):
                if n % 5 == 0:
                    self.summary.msg.setText(f"Gerando o resumo… página {n + 1} de {total}")
                    QApplication.processEvents()
            try:
                self.sum_data = resumo.summarize(self.paras, self.view.words, progress)
            finally:
                QApplication.restoreOverrideCursor()
            secs = (datetime.now() - t0).total_seconds()
            self.status_lbl.setText(f"Resumo pronto em {secs:.1f} s.")
            if f:
                try:
                    f.write_text(json.dumps(self.sum_data, ensure_ascii=False), "utf-8")
                except OSError:
                    pass
        self._apply_summary()

    def _apply_summary(self):
        if not self.sum_data:
            return
        if self.mode == "resumo":
            self.reader.stop()
            self._exit_summary_mode()
        size = self.settings.value("resumo_tamanho", "medio")
        frases = self.sum_data["frases"]
        self.sum_paras = []
        for pos in self.sum_data["selecao"].get(size, []):
            pg, i0, i1, text = frases[pos]
            rects = self.view.selection_info(pg, i0, i1)[1]
            self.sum_paras.append(Paragraph(pg, rects or [pymupdf.Rect()], text, rects))
        self.summary.set_sentences([(p.page, p.text) for p in self.sum_paras],
                                   self.sum_data.get("total_frases", len(frases)))
        self._on_summary_marks(self.summary.chk.isChecked())

    def _on_summary_size(self, size: str):
        self.settings.setValue("resumo_tamanho", size)
        self._apply_summary()

    def _on_summary_marks(self, on: bool):
        self.settings.setValue("resumo_destacar", "true" if on else "false")
        marks: dict[int, list[pymupdf.Rect]] = {}
        if on:
            for s in self.sum_paras:
                marks.setdefault(s.page, []).extend(s.lines)
        self.view.set_summary_marks(marks)

    def _listen_summary(self, pos: int):
        if not self.sum_paras:
            return
        if self.mode != "resumo":
            self._doc_pos = self.reader.current
            self.reader.set_paragraphs(self.sum_paras)
            self.mode = "resumo"
            self.view.set_current(-1, scroll=False)
        self.reader.play_from(max(0, pos))

    def _exit_summary_mode(self):
        if self.mode != "resumo":
            return
        self.reader.set_paragraphs(self.paras)   # para a voz; ainda no modo resumo
        self.mode = "doc"
        self.view.set_reading_override(None)
        if self._doc_pos >= 0:
            self.reader.current = self._doc_pos
            self.view.set_current(self._doc_pos, scroll=False)

    def _jump_to_sentence(self, pos: int):
        if 0 <= pos < len(self.sum_paras):
            s = self.sum_paras[pos]
            self.view.scroll_to_rect(s.page, s.rect)

    def _copy_summary(self):
        if not self.sum_paras:
            return
        lines = [f"Resumo — {Path(self.path).name}" if self.path else "Resumo", ""]
        last = None
        for s in self.sum_paras:
            if s.page != last:
                if last is not None:
                    lines.append("")
                lines.append(f"Pág. {s.page + 1}")
                last = s.page
            lines.append(f"• {s.text}")
        QApplication.clipboard().setText("\n".join(lines))
        self.status_lbl.setText("Resumo copiado.")

    def _on_summary_context(self, pos: int, gpos):
        s = self.sum_paras[pos]
        menu = QMenu(self)
        a_mark = menu.addAction("Sublinhar esta frase")
        a_listen = menu.addAction("Ouvir o resumo a partir daqui")
        a_copy = menu.addAction("Copiar frase")
        chosen = menu.exec(gpos)
        if chosen is a_mark:
            self.store.add(s.page, s.text, s.lines or s.rects)
            self._refresh_marks()
            self.status_lbl.setText(f"Frase sublinhada (página {s.page + 1}).")
        elif chosen is a_listen:
            self._listen_summary(pos)
        elif chosen is a_copy:
            QApplication.clipboard().setText(s.text)
            self.status_lbl.setText("Frase copiada.")

    def _on_state(self, s):
        st = self.style()
        if s in ("lendo", "carregando"):
            self.a_play.setIcon(st.standardIcon(QStyle.SP_MediaPause))
            self.a_play.setText("Pausar")
        else:
            self.a_play.setIcon(st.standardIcon(QStyle.SP_MediaPlay))
            self.a_play.setText("Continuar" if s == "pausado" else "Ler")
        self._update_status()
        if s == "parado":
            self._save_position()

    def _on_online_failed(self, err):
        local_idx = next((i for i in range(self.voice_cb.count())
                          if (self.voice_cb.itemData(i) or ("",))[0] == "local"), -1)
        msg = ("Não consegui gerar a voz online (sem internet?).\n\n"
               f"Detalhe: {err}")
        if local_idx >= 0:
            msg += "\n\nVou trocar para a voz do Windows (offline) e continuar."
        QMessageBox.warning(self, APP_NAME, msg)
        if local_idx >= 0:
            cur = self.reader.current
            self.voice_cb.setCurrentIndex(local_idx)
            self.reader.play_from(cur)

    def _on_voice(self, i):
        d = self.voice_cb.itemData(i)
        if not d:
            return
        self.reader.set_voice(tuple(d))
        self.reader.set_speed(self.speed_sl.value() / 10)
        self.settings.setValue("voice", f"{d[0]}:{d[1]}")

    def _on_speed(self, v):
        speed = v / 10
        self.speed_lbl.setText(f"{speed:.1f}x")
        self.reader.set_speed(speed)
        self.settings.setValue("speed", v)

    def _on_page(self, pno):
        if self.doc:
            self.page_lbl.setText(f"  Página {pno + 1} de {len(self.doc)}  ")

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_PageDown:
            self.view.go_to_page(self.view.current_page() + 1)
        elif e.key() == Qt.Key_PageUp:
            self.view.go_to_page(self.view.current_page() - 1)
        else:
            super().keyPressEvent(e)


def _diagnostico(out: Path) -> int:
    lines = [f"executavel: {getattr(sys, 'frozen', False)}", f"pasta de dados: {APP_DIR}",
             f"icone: {(RES_DIR / 'icone' / 'coruja.ico').exists()}",
             f"pymupdf: {pymupdf.VersionBind}"]
    tts = QTextToSpeech()
    lines.append(f"vozes windows: {[v.name() for v in tts.availableVoices()]}")
    player = QMediaPlayer()
    lines.append(f"tocador de audio disponivel: {player.isAvailable()}")
    try:
        p = CACHE_DIR / "diagnostico.mp3"
        asyncio.run(edge_tts.Communicate("Teste.", EDGE_VOICES[0][0]).save(str(p)))
        lines.append(f"voz online: ok ({p.stat().st_size} bytes)")
        # toca o mp3 sem som até o fim, para confirmar que o decodificador veio no pacote
        audio = QAudioOutput()
        audio.setVolume(0.0)
        player.setAudioOutput(audio)
        loop = QEventLoop()
        result = {"status": "tempo esgotado"}

        def on_status(st):
            if st in (QMediaPlayer.MediaStatus.EndOfMedia, QMediaPlayer.MediaStatus.InvalidMedia):
                result["status"] = st.name
                loop.quit()
        player.mediaStatusChanged.connect(on_status)
        player.setSource(QUrl.fromLocalFile(str(p)))
        player.play()
        QTimer.singleShot(8000, loop.quit)
        loop.exec()
        lines.append(f"tocar mp3: {result['status']}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"voz online: ERRO {type(e).__name__}: {e}")
    lines.append(f"resumo: versao {resumo.ALGO_VERSION}")
    out.write_text("\n".join(lines), "utf-8")
    return 0


def main():
    if sys.platform == "win32":
        # faz a barra de tarefas mostrar o ícone do app em vez do ícone do Python
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Leitture.App")
        except (AttributeError, OSError):
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    icon_path = RES_DIR / "icone" / "coruja.ico"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 10))
    if "--diagnostico" in sys.argv:
        # verificação do pacote: escreve o que funciona num arquivo e fecha
        out = Path(sys.argv[sys.argv.index("--diagnostico") + 1])
        sys.exit(_diagnostico(out))
    win = MainWindow()
    win.show()
    args = [a for a in sys.argv[1:] if a.lower().endswith(".pdf")]
    if args:
        QTimer.singleShot(50, lambda: win.open_file(args[0]))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
