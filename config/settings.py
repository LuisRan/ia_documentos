"""
config/settings.py
Configuracion central. Todos los valores configurables viven aqui.
Para integracion futura con Flask/env vars, solo hay que leer de os.environ.
"""
from pathlib import Path

# ── Rutas ─────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

INPUT_DIR        = DATA_DIR / "input"
RAW_TEXT_DIR     = DATA_DIR / "output" / "raw_text"
JSON_RESULTS_DIR = DATA_DIR / "output" / "json_results"
LOGS_DIR         = DATA_DIR / "logs"

for _d in [INPUT_DIR, RAW_TEXT_DIR, JSON_RESULTS_DIR, LOGS_DIR]:
    _d.mkdir(parents=True, exist_ok=True)

# ── Validacion de PDF ─────────────────────────────────────────────────────────
PDF_MAX_SIZE_MB = 10
PDF_MAX_PAGES   = 4

# ── Ollama / LLM ──────────────────────────────────────────────────────────────
OLLAMA_HOST = "http://localhost:11434"

# Modelo recomendado por nivel de precision:
#
#   qwen2.5:7b    -> [RECOMENDADO] mejor precision local (~4.7 GB RAM, ~20-40s/doc)
#                    excelente seguimiento de instrucciones, raramente alucina
#                    instalacion: ollama pull qwen2.5:7b
#
#   qwen3:4b      -> alternativa equilibrada (~3 GB RAM, ~30s/doc)
#                    instalacion: ollama pull qwen3:4b
#
#   qwen3:1.7b    -> rapido pero alucina con docs complejos (~1.4 GB RAM)
#                    NO recomendado: tiende a inventar CURPs y claves de elector
#                    instalacion: ollama pull qwen3:1.7b
#
#   gemma3:4b     -> alternativa solida no-Qwen (~3 GB RAM)
#                    instalacion: ollama pull gemma3:4b
#
# Para datos sensibles (CURP, clave de elector, codigos numericos) la diferencia
# entre qwen2.5:7b y qwen3:1.7b es enorme. Si tienes >= 8 GB de RAM, usa 7b.
OLLAMA_MODEL = "qwen2.5:7b"

LLM_TIMEOUT     = 240   # segundos (mas tiempo para 7b)
LLM_TEMPERATURE = 0     # determinista

# ── Pipeline ──────────────────────────────────────────────────────────────────
# "llm_first" -> hibrido regex + LLM (recomendado)
# "regex_first" -> solo regex, sin LLM (rapido pero menor precision)
EXTRACTION_STRATEGY = "llm_first"

# ── Anti-alucinacion ──────────────────────────────────────────────────────────
# Si True: cada valor que el LLM produzca para campos protegidos (CURP, clave
# de elector, codigos numericos, fechas, etc.) DEBE aparecer literalmente en
# el texto crudo del OCR. Si no aparece -> se reemplaza por null.
#
# Esto previene el problema CRITICO de que un LLM pequeño (qwen3:1.7b) memorice
# patrones de INEs reales en su entrenamiento y los devuelva como si fueran
# datos del documento procesado.
#
# DEJA ESTO EN True. Si lo desactivas, los datos sensibles pueden ser inventados.
ANTI_HALLUCINATION = True

# ── Version del pipeline (se incluye en el envelope JSON) ─────────────────────
PIPELINE_VERSION = "0.2.0"
