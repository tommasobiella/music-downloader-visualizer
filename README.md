# Music Downloader / Visualizer

Applicazione desktop standalone (finestra nativa via `pywebview` con Edge WebView2 su Windows 11 e WebKit su macOS, oppure in browser con flag `--browser`) a tre macro-funzioni indipendenti:

1. **Download Musicale Rapido (MP3 320 kbps)**: scarica brani singoli o elenchi batch (`canzoni.txt` o testo libero `Artista - Titolo` / link YouTube / SoundCloud) tramite `yt-dlp` + `ffmpeg`, applicando automaticamente tag ID3 e copertina HD in `Downloaded_Tracks/`. Supporta l'annullamento immediato del batch in corso.
2. **Smart Stem Splitter (`HTDemucs` 6-Stem)**: separa qualsiasi brano caricato o già scaricato in tracce WAV lossless a 16-bit, estraendo il nome reale dai tag ID3 e salvando la cartella dedicata in `Stems_Library/<Artista - Titolo>/` (pronta anche per DAW e software DJ come Rekordbox):
   - **`Tutto (Auto-rileva presenti)`**: filtra automaticamente il bleed/silenzio e classifica la traccia `other` nel timbro reale rilevato (`brass.wav`, `strings.wav` o `synth.wav`), esportando solo gli strumenti effettivamente presenti nel brano.
   - **`Selezione manuale`**: permette di scegliere esattamente quali stem esportare (`vocals`, `drums`, `bass`, `guitar`, `piano`, `other`).
   - Gestione coda GPU/CPU sequenziale e supporto per l'annullamento dei job in coda o in corso.
3. **Visualizer Paint-Splash Reattivo**: motore grafico Canvas 2D su nero puro (`#000000` in silenzio) con colorazione armonica sul Circolo delle Quinte, 1 colpo = 1 splash sulle percussioni, deformazione continua per voce e strumenti sostenuti, splash dedicati per le note del basso, deadzone stereo configurabile e **impostazioni visive persistenti salvate in `settings.json`**. Supporta tre sorgenti indipendenti:
   - **Live PC (0 ms)** via WASAPI loopback su Windows (su macOS/Linux richiede un dispositivo virtuale di loopback come BlackHole e il pacchetto opzionale `pyaudio`).
   - **Brani 6-Stem** con mixer audio+visivo Solo/Mute in tempo reale.
   - **File Singolo Diretto** (es. `bass.wav` o qualsiasi MP3/WAV/FLAC).

---

## Requisiti di Sistema

- **Python 3.10 o superiore** (su Windows spuntare **"Add Python to PATH"** in fase di installazione).
- **FFmpeg** nel `PATH` di sistema (su Windows, se assente nella scheda Download viene scaricato automaticamente da `downloader_engine.py` in locale; su macOS installarlo con `brew install ffmpeg`).
- **Accelerazione GPU (opzionale consigliata)**:
  - **Windows / Linux**: scheda grafica **NVIDIA CUDA** per accelerare di ~10x la separazione `HTDemucs` 6-Stem.
  - **macOS (Apple Silicon M1/M2/M3/M4)**: accelerazione automatica via **Apple Silicon MPS** (`torch.backends.mps`).
  - In assenza di GPU compatibile, l'app usa automaticamente la **CPU**.
- **Nota sul primo avvio dello Stem Splitter**: la prima separazione stem scarica automaticamente una sola volta il modello **`HTDemucs` (~180 MB)** da HuggingFace (è quindi richiesta una connessione internet attiva al primo utilizzo; le esecuzioni successive funzionano completamente offline).

---

## Installazione & Avvio Rapido (Windows)

### Opzione A — Doppio clic (Consigliata)
1. Scarica o estrai la cartella **`Music Downloader - Visualizer`** dove preferisci.
2. Fai doppio clic su **`Avvia_Windows.bat`**.
   - Al primo avvio lo script controlla se le librerie Python sono già installate; in caso contrario crea un ambiente isolato `.venv` e installa automaticamente tutto da `requirements.txt`.
3. L'applicazione si apre direttamente in una **finestra desktop nativa** (`pywebview` + Edge WebView2 su Windows 11). Se preferisci aprirla nel browser di sistema su `http://127.0.0.1:18765/`, avvia `python server.py --browser`.
4. *(Opzionale)* Fai doppio clic su **`Crea_Icona_Desktop.bat`** per creare un collegamento rapido sul Desktop.

### Opzione B — Da Terminale / GitHub Clone
```powershell
git clone <URL_DEL_TUO_REPO>
cd "Music Downloader - Visualizer"
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python server.py
# Oppure per aprire nel browser invece della finestra nativa:
# python server.py --browser
```

### Accelerazione GPU NVIDIA (Opzionale per Stem Splitter ultra-veloce)
Se hai una GPU NVIDIA (es. RTX serie 3000/4000/5000) e `pip install -r requirements.txt` ha installato PyTorch solo CPU, attiva il `.venv` ed esegui:
```powershell
pip install --upgrade torch torchaudio --index-url https://download.pytorch.org/whl/cu128
```

---

## Installazione & Avvio Rapido (macOS / Linux)

1. Apri il Terminale nella cartella del progetto e installa FFmpeg se mancante:
   ```bash
   brew install ffmpeg
   ```
2. Rendi eseguibile e lancia **`Avvia_Mac.command`**:
   ```bash
   chmod +x Avvia_Mac.command
   ./Avvia_Mac.command
   ```
   Su macOS l'app si apre nella finestra desktop nativa (`pywebview` + WebKit) e sfrutta automaticamente **Apple Silicon MPS** sui Mac con chip serie M. È comunque disponibile `python server.py --browser` per l'apertura in browser.
   *(Nota sulla modalità Live su macOS / Linux: la cattura audio di sistema Live richiede un dispositivo virtuale di loopback come **BlackHole** e l'installazione opzionale di **`pyaudio`**; le modalità Brani 6-Stem, File Singolo, Download 320k e Smart Stem Splitter funzionano nativamente.)*

---

## Condivisione con Amici (Pacchetto ZIP Pulito)

Per creare un archivio `.zip` pronto da inviare senza includere il tuo ambiente `.venv`, i log o i brani privati:
- Fai doppio clic su **`Crea_Pacchetto_ZIP.bat`**.
- Verrà creato `Music_Downloader_Visualizer_Shareable.zip` nella cartella superiore.

---

## Struttura del Progetto

```text
Music Downloader - Visualizer/
├── server.py                  # Server HTTP + WebSocket unificato (FastAPI + Uvicorn) + launcher finestra nativa pywebview (--browser supportato)
├── settings.json              # Impostazioni visive persistenti del Visualizer (creato/aggiornato automaticamente)
├── requirements.txt           # Dipendenze Python multi-piattaforma
├── Avvia_Windows.bat          # Launcher 1-click Windows con auto-setup .venv
├── Avvia_Mac.command          # Launcher 1-click macOS
├── Crea_Icona_Desktop.bat     # Crea scorciatoia sul Desktop Windows
├── Crea_Pacchetto_ZIP.bat     # Esporta archivio condivisibile pulito
├── canzoni.txt                # Elenco di esempio per il batch downloader
├── backend/
│   ├── downloader_engine.py   # Engine yt-dlp + FFmpeg MP3 320k + tag ID3 + copertine + cancel batch
│   ├── stem_engine.py         # Engine Smart HTDemucs 6-Stem (CUDA/MPS/CPU, auto-detect, coda GPU, cancel)
│   └── audio_engine.py        # Engine audio WASAPI Live + streaming WAV mixer + DSP 60Hz
├── frontend/
│   ├── index.html             # Interfaccia a 3 tab indipendenti
│   ├── css/styles.css         # Precision Dark UI (WCAG 2.2 AA, layout responsivo)
│   └── js/
│       ├── visualizer.js      # Renderer 2D Paint-Splash & Droplets su nero puro
│       └── app.js             # Controller REST + WebSocket + Solo/Mute + Impostazioni persistenti
├── Downloaded_Tracks/         # Cartella output MP3 scaricati
├── Stems_Library/             # Cartella librerie 6-Stem salvate
└── logs/                      # Log strutturati dell'applicazione (app.log)
```
