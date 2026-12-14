# 🦉 Leitture

**Leitture** é um leitor de PDF para Windows que lê o texto em voz alta. Enquanto a voz lê, o parágrafo atual fica marcado em amarelo na página e a tela acompanha sozinha, então dá para ouvir e acompanhar com os olhos ao mesmo tempo, ou só ouvir enquanto faz outra coisa.

Além de ler, o Leitture deixa você sublinhar trechos, fazer anotações e gerar um resumo do PDF com as frases mais importantes. O resumo é feito no próprio computador, sem inteligência artificial e sem enviar o texto para lugar nenhum.

---

## O que ele faz

### Leitura em voz alta
- Lê o PDF parágrafo por parágrafo, marcando em amarelo o que está sendo lido.
- **Clique em qualquer parágrafo** para a leitura começar dali.
- Vozes naturais da Microsoft em português do Brasil (Francisca, Antonio, Thalita), de Portugal, em inglês e em espanhol, que precisam de internet.
- Vozes do próprio Windows (Maria, Daniel), que funcionam sem internet. Se a internet cair no meio da leitura, o app troca para elas sozinho.
- Velocidade de 0,5x a 2,5x, sem deixar a voz fina.
- Não lê os números de citação (o "¹" de "vigília¹").
- Lembra onde você parou em cada PDF.

### Sublinhados e anotações
- **Clique e arraste** para selecionar um trecho. Ao soltar o mouse aparecem as opções: *Sublinhar*, *Sublinhar e anotar*, *Ler a partir daqui* e *Copiar*.
- Na aba **Sublinhados** ficam todos os trechos sublinhados do PDF. Ao clicar num deles, o app mostra o trecho completo e um campo para escrever a anotação, que é salva automaticamente.
- Trechos com anotação ganham um marcador ✎ na margem, e a anotação aparece ao passar o mouse.
- **Botão direito** num trecho sublinhado permite editar a anotação ou remover o sublinhado.

### Resumo (sem IA)
- A aba **Resumo** mostra as frases centrais do PDF, agrupadas por página.
- Três tamanhos: curto, médio e longo.
- **Ouvir resumo:** a voz lê só as frases do resumo, marcando cada uma no PDF.
- **Destacar frases no PDF:** pinta as frases do resumo de verde na página.
- Um livro de 100 páginas é resumido em poucos segundos.
- O método é o *TextRank*: cada frase "vota" nas frases parecidas com ela, e as mais votadas são as mais centrais do texto. O resumo usa só frases que estão no próprio PDF, então nunca inventa nada.

### Atalhos de teclado

| Tecla | O que faz |
|---|---|
| `Espaço` | Ler / pausar |
| `←` `→` | Parágrafo anterior / próximo |
| `Ctrl + O` | Abrir PDF |
| `Ctrl + roda do mouse` ou `Ctrl + / -` | Zoom |
| `Ctrl + U` | Sublinhar o parágrafo que está sendo lido |
| `Ctrl + B` | Mostrar / esconder o painel lateral |
| `Page Up` / `Page Down` | Página anterior / próxima |

Também dá para **arrastar um PDF** para a janela, ou soltar o PDF em cima do `Leitture.exe`.

---

## Como baixar e usar

1. Vá em **[Releases](../../releases)**, aqui no GitHub, e baixe o `Leitture.exe`.
2. Coloque o `.exe` numa pasta sua (por exemplo, `Documentos\Leitture`) e abra.
3. Como o executável não tem assinatura digital, o Windows pode mostrar o aviso "O Windows protegeu o computador". Clique em **Mais informações → Executar assim mesmo**.

Não precisa instalar mais nada. Os sublinhados e anotações são salvos numa pasta `anotacoes`, criada ao lado do `.exe`.

---

## Rodar a partir do código

Precisa do [Python 3.11](https://www.python.org/downloads/) ou mais novo.

```powershell
git clone <endereço deste repositório>
cd Leitture
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\pythonw.exe leitor_pdf.py
```

### Gerar o executável

Depois de mudar o código, rode na pasta do projeto:

```powershell
.\gerar_executavel.ps1
```

Ele usa o PyInstaller com a receita `build_exe/Leitture.spec` e deixa o `Leitture.exe` pronto na pasta do projeto.

---

## Estrutura do projeto

| Arquivo | O que é |
|---|---|
| `leitor_pdf.py` | O app: janela, leitura do PDF, voz, sublinhados, anotações e a aba Resumo |
| `resumo.py` | O cálculo do resumo (TextRank), sem bibliotecas externas |
| `icone/` | Ícone da corujinha e a licença dele |
| `build_exe/Leitture.spec` | Receita do PyInstaller para gerar o `.exe` |
| `gerar_executavel.ps1` | Gera o `.exe` de novo com um comando |
| `requirements.txt` | Bibliotecas Python usadas |

---

## Privacidade

- **Sublinhados, anotações e resumos** ficam só no seu computador.
- **O resumo** é calculado no seu computador, sem internet.
- **As vozes online** (Francisca, Antonio etc.) usam o serviço de voz da Microsoft: o texto de cada trecho lido é enviado para lá para virar áudio. Para PDFs sigilosos, use as vozes do Windows (marcadas como *offline*), que não enviam nada.

## Limitações

- PDFs escaneados (só imagem) abrem normalmente, mas não têm texto para ler em voz alta nem para resumir.
- Em páginas com layout complicado (várias colunas, caixas espalhadas), às vezes um parágrafo sai dividido ou a ordem de leitura fica estranha.
- PDFs com senha ainda não são suportados.

---

## Feito com

- [PySide6](https://doc.qt.io/qtforpython-6/) (Qt): janela, áudio e vozes do Windows
- [PyMuPDF](https://pymupdf.readthedocs.io/): abrir, desenhar e extrair o texto do PDF (licença AGPL-3.0)
- [edge-tts](https://github.com/rany2/edge-tts): vozes neurais da Microsoft
- [PyInstaller](https://pyinstaller.org/): geração do executável
- Ícone: coruja 3D do [Fluent Emoji](https://github.com/microsoft/fluentui-emoji), da Microsoft (licença MIT, em `icone/LICENSE-fluentui-emoji.txt`)
