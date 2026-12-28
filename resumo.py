"""
Resumo extrativo (sem IA) para o Leitture.

Método: TextRank. O texto é dividido em frases; cada frase "vota" nas frases
com que compartilha palavras importantes (TF-IDF + similaridade de cosseno),
e um PageRank sobre esse grafo dá a nota de cada frase. O resumo são as frases
mais bem votadas, espalhadas pelo documento inteiro e sem repetir a mesma ideia.

Não usa nenhuma biblioteca externa além do pymupdf (já usado pelo app).
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass

ALGO_VERSION = 2   # 2: um resumo por bloco de 50 páginas

# tamanho do resumo: (fração das frases, mínimo, máximo)
SIZES = {
    "curto": (0.05, 5, 40),
    "medio": (0.10, 8, 90),
    "longo": (0.20, 12, 180),
}
BLOCK_PAGES = 50   # um resumo a cada 50 páginas (cada bloco tem a sua cota de frases)

_STOP_RAW = """
a o e é de do da dos das em no na nos nas um uma uns umas para pra por com sem que se ao aos à às
ou mas como mais menos muito muita muitos muitas já não sim seu sua seus suas ele ela eles elas
isso isto esse essa este esta esses essas estes estas aquele aquela aqueles aquelas aquilo há ser
são foi foram era eram está estão estar estava ter tem têm tinha tinham pode podem poderia entre sobre
também quando onde qual quais quem porque pois então assim ainda só cada outro outra outros outras
mesmo mesma mesmos mesmas todos todas todo toda lhe lhes me te nós você vocês eu meu minha
nosso nossa dele dela deles delas num numa pelo pela pelos pelas até após antes depois sendo sido
tendo fazer feito faz vez vezes ser sobre ainda apenas bem tão tanto tanta lo la los las seja sejam
the of and to in is are was were be been being for on with as by at from that this these those
it its an or not but which who whom their they we our you your he she his her them than then there
here also such can may might will would should could into about more most other some any all each
both has have had do does did et al fig figura tabela p pp
"""


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def _norm(word: str) -> str:
    w = _strip_accents(word.lower())
    w = re.sub(r"[^a-z]", "", w)
    return w[:7]   # "radical" grosseiro: ansiedade/ansioso/ansiosa ficam parecidos


STOP = {_norm(w) for w in _STOP_RAW.split()}

_ABBREV = {"sr", "sra", "dr", "dra", "prof", "profa", "p", "pp", "fig", "figs", "tab", "ed",
           "eds", "vol", "n", "no", "nº", "cap", "et", "al", "etc", "ex", "eg", "ie", "vs",
           "cf", "op", "cit", "ibid", "jr", "st", "mr", "mrs", "ms", "aprox", "obs", "pág"}
_END_TOKEN = re.compile(r"[.!?…][\"”»')\]]*$")
# número de citação grudado na palavra ou no parêntese: "vigília1." -> "vigília.";
# "psiquiátricos9,10." -> "psiquiátricos."; "(GWAS)24–26," -> "(GWAS),"
_GLUED_CIT = re.compile(r"(?:(?<=[^\W\d_])|(?<=[)\]]))\d+(?:[–,\-]\d+)*(?=[\s.,;:!?)\]”\"»]|$)")
_WORD = re.compile(r"\w+", re.UNICODE)
# cara de referência bibliográfica: "Lane, J. M. ...", links, DOI, "(2019)." no fim de citação
_REFERENCE = re.compile(
    r"^[A-ZÀ-Ý][\w'’-]+,\s(?:[A-Z]\.\s?){1,3}|(?i:https?://|www\.|\bdoi\b)|\d+\(\d+\):\s?\d+")


@dataclass
class Sentence:
    page: int      # página (começa em 0)
    i0: int        # índice da primeira palavra na página
    i1: int        # índice da última palavra na página
    text: str
    para: int      # parágrafo de onde veio
    words: int     # quantidade de palavras


def _is_abbrev(tok: str) -> bool:
    if not tok.endswith("."):
        return False
    base = tok.rstrip(".\"”»')]").lower().replace(".", "")
    return base in _ABBREV or (len(base) == 1 and base.isalpha())


def _starts_sentence(tok: str) -> bool:
    c = tok.lstrip("\"“«'(—–-[")[:1]
    return bool(c) and (c.isupper() or c.isdigit())


def _join_tokens(toks: list[tuple[str, tuple]]) -> str:
    out = ""
    prev_line = None
    for t, line in toks:
        if not out:
            out = t
        elif out.endswith("-") and line != prev_line and t[:1].islower():
            out = out[:-1] + t   # palavra quebrada no fim da linha
        else:
            out += " " + t
        prev_line = line
    out = _GLUED_CIT.sub("", unicodedata.normalize("NFKC", out).replace("\xad", ""))
    return re.sub(r"\s+", " ", out).strip()


def _repeated_paragraphs(paras) -> set[int]:
    """Cabeçalhos e rodapés: textos curtos que se repetem em várias páginas."""
    pages_of: dict[str, set[int]] = defaultdict(set)
    key_of = {}
    for i, p in enumerate(paras):
        if len(p.text) > 160:
            continue
        k = re.sub(r"[\d\W_]+", "", p.text.lower())
        if k:
            key_of[i] = k
            pages_of[k].add(p.page)
    return {i for i, k in key_of.items() if len(pages_of[k]) >= 3}


def build_sentences(paras, words_of, progress=None) -> list[Sentence]:
    """Divide o texto em frases, guardando onde cada uma está na página.

    paras: parágrafos do app (com .page, .rects, .text)
    words_of(pno): palavras da página como (Rect, texto, bloco, linha), na ordem de leitura.
    """
    skip = _repeated_paragraphs(paras)
    by_page: dict[int, list[int]] = defaultdict(list)
    for i, p in enumerate(paras):
        if i not in skip:
            by_page[p.page].append(i)

    out: list[Sentence] = []
    pages = sorted(by_page)
    for n, pno in enumerate(pages):
        if progress:
            progress(n, len(pages))
        ws = words_of(pno)
        owner = [-1] * len(ws)
        for idx in by_page[pno]:
            rects = paras[idx].rects
            for k, w in enumerate(ws):
                if owner[k] != -1:
                    continue
                r = w[0]
                cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
                for pr in rects:
                    if pr.x0 - 2 <= cx <= pr.x1 + 2 and pr.y0 - 2 <= cy <= pr.y1 + 2:
                        owner[k] = idx
                        break

        cur: list[int] = []

        def flush():
            if cur:
                toks = [(ws[k][1], (ws[k][2], ws[k][3])) for k in cur]
                text = _join_tokens(toks)
                if text:
                    out.append(Sentence(pno, cur[0], cur[-1], text, owner[cur[0]],
                                        len(_WORD.findall(text))))
                cur.clear()

        for k in range(len(ws)):
            o = owner[k]
            if o < 0:
                flush()
                continue
            if cur and owner[cur[-1]] != o:
                flush()
            cur.append(k)
            tok = ws[k][1]
            if _END_TOKEN.search(tok) and not _is_abbrev(tok):
                nxt = k + 1
                if nxt >= len(ws) or owner[nxt] != o or _starts_sentence(ws[nxt][1]):
                    flush()
        flush()
    return out


def score(sents: list[Sentence]) -> tuple[list[float], list[dict[int, float]]]:
    """Nota TextRank de cada frase + similaridades (para evitar frases repetidas)."""
    n = len(sents)
    if n == 0:
        return [], []
    bags = []
    df: Counter = Counter()
    for s in sents:
        terms = Counter(t for t in (_norm(w) for w in _WORD.findall(s.text))
                        if len(t) > 2 and t not in STOP)
        bags.append(terms)
        df.update(terms.keys())
    idf = {t: math.log((n + 1) / (c + 0.5)) for t, c in df.items()}
    vecs = [{t: (1 + math.log(c)) * idf[t] for t, c in b.items()} for b in bags]
    norms = [math.sqrt(sum(x * x for x in v.values())) or 1.0 for v in vecs]

    inv: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for i, v in enumerate(vecs):
        for t, x in v.items():
            inv[t].append((i, x))
    cap = max(60, int(n * 0.15))   # termos em frases demais não ajudam a distinguir
    sim: list[dict[int, float]] = [defaultdict(float) for _ in range(n)]
    for lst in inv.values():
        if len(lst) < 2 or len(lst) > cap:
            continue
        for a in range(len(lst)):
            i, xi = lst[a]
            for b in range(a + 1, len(lst)):
                j, xj = lst[b]
                v = xi * xj
                sim[i][j] += v
                sim[j][i] += v
    for i in range(n):
        d = sim[i]
        for j in d:
            d[j] /= norms[i] * norms[j]

    # PageRank
    damp = 0.85
    out_sum = [sum(d.values()) for d in sim]
    pr = [1.0 / n] * n
    for _ in range(40):
        dangling = sum(pr[i] for i in range(n) if out_sum[i] == 0)
        base = (1 - damp) / n + damp * dangling / n
        new = [base] * n
        for i, d in enumerate(sim):
            if out_sum[i] == 0:
                continue
            f = damp * pr[i] / out_sum[i]
            for j, v in d.items():
                new[j] += f * v
        pr = new

    scores = []
    for s, p in zip(sents, pr):
        if s.words < 8 or _REFERENCE.search(s.text):   # títulos, fragmentos e bibliografia
            scores.append(0.0)
        elif s.words > 70:       # frases enormes cansam no resumo
            scores.append(p * 0.6)
        else:
            scores.append(p)
    return scores, sim


def select(sents: list[Sentence], scores: list[float], sim: list[dict[int, float]],
           size: str) -> list[int]:
    """Escolhe as frases do resumo, espalhadas pelo documento, sem repetir ideias."""
    cand = [i for i, sc in enumerate(scores) if sc > 0]
    if not cand:
        return []
    ratio, lo, hi = SIZES[size]
    k = min(len(cand), max(lo, min(hi, round(len(cand) * ratio))))

    segs: dict[int, list[int]] = defaultdict(list)
    for i in cand:
        segs[sents[i].page // BLOCK_PAGES].append(i)
    quotas = {}
    for sg, lst in segs.items():
        quotas[sg] = len(lst) * k / len(cand)
    # arredonda mantendo o total
    alloc = {sg: int(q) for sg, q in quotas.items()}
    rest = k - sum(alloc.values())
    for sg in sorted(quotas, key=lambda s: quotas[s] - alloc[s], reverse=True)[:rest]:
        alloc[sg] += 1

    chosen: list[int] = []
    for sg, lst in segs.items():
        picked: list[int] = []
        for i in sorted(lst, key=lambda i: scores[i], reverse=True):
            if len(picked) >= alloc[sg]:
                break
            if any(sim[i].get(j, 0.0) > 0.55 for j in chosen + picked):
                continue   # muito parecida com uma frase já escolhida
            picked.append(i)
        chosen.extend(picked)
    return sorted(chosen)


def block_label(page: int, npages: int) -> str:
    """Título do bloco de 50 páginas em que a página (começando em 0) está: "Páginas 1–50"."""
    start = page // BLOCK_PAGES * BLOCK_PAGES
    end = min(start + BLOCK_PAGES, npages)
    return f"Página {start + 1}" if end == start + 1 else f"Páginas {start + 1}–{end}"


def summarize(paras, words_of, progress=None) -> dict:
    """Calcula tudo de uma vez e devolve algo que pode ir para JSON."""
    sents = build_sentences(paras, words_of, progress)
    scores, sim = score(sents)
    picks = {size: select(sents, scores, sim, size) for size in SIZES}
    # guarda só as frases que aparecem em algum tamanho de resumo
    used = sorted(set().union(*picks.values()))
    pos = {i: n for n, i in enumerate(used)}
    return {
        "versao": ALGO_VERSION,
        "total_frases": len(sents),
        "frases": [[sents[i].page, sents[i].i0, sents[i].i1, sents[i].text] for i in used],
        "selecao": {size: [pos[i] for i in lst] for size, lst in picks.items()},
    }
