# ia_documentos — Pipeline de Extraccion de Documentos de Identidad Mexicanos

Pipeline local en Python que extrae datos estructurados de documentos de identidad
oficiales mexicanos (INE, Acta de Nacimiento, Pasaporte, Constancia de CURP) usando
una combinacion de OCR (Docling + Pytesseract) y LLM local (Ollama).

## Caracteristicas Clave

- **Local y privado**: todos los datos se procesan en tu equipo, nunca se envian a la nube.
- **Hibrido regex + LLM**: el regex extrae lo determinista, el LLM completa el resto.
- **Anti-alucinacion**: cada campo del LLM se valida contra el texto crudo OCR.
  Si el LLM inventa un dato que no esta en el documento, se descarta automaticamente.
- **OCR adaptativo**: estrategia diferente por tipo de documento.
  Para CURP: forza OCR sobre la zona util superior. Para Pasaporte: combina Docling + Pytesseract.
- **Lazy loading**: arranque rapido (~600ms), Docling se carga solo al procesar el primer PDF.

## Instalacion

### Requisitos del sistema

```bash
# Linux
sudo apt-get install poppler-utils tesseract-ocr tesseract-ocr-spa

# macOS
brew install poppler tesseract tesseract-lang
```

### Dependencias Python

```bash
pip install -r requirements.txt
```

### Ollama y modelo

```bash
# Instalar Ollama: https://ollama.com/download

# Descargar el modelo recomendado (mejor precision):
ollama pull qwen2.5:7b

# Alternativas mas ligeras:
# ollama pull qwen3:4b      # ~3 GB RAM, calidad media-alta
# ollama pull qwen3:1.7b    # ~1.4 GB RAM, alucina con datos sensibles
```

El modelo recomendado por defecto es `qwen2.5:7b` (4.7 GB en disco, ~6 GB RAM).
Si tu maquina tiene poca RAM, puedes cambiar a `qwen3:4b` en `config/settings.py`.

## Uso

```bash
# Coloca tus PDFs en data/input/

# Menu interactivo:
python run_local.py

# Directo con archivo:
python run_local.py mi_ine.pdf --user_id usuario_001

# Verificar estado del servicio:
python run_local.py --health
```

## Estructura del Proyecto

```
ia_documentos/
├── README.md                       # este archivo
├── OCR_STRATEGY.md                 # detalle de la estrategia OCR
├── TODO_FLASK.md                   # guia para integrar con Flask
├── requirements.txt
├── pyproject.toml                  # config pytest + coverage
├── run_local.py                    # CLI interactivo
├── config/
│   └── settings.py                 # toda la configuracion centralizada
├── domain/
│   ├── entities/documento.py       # entidades del dominio
│   ├── ports/interfaces.py         # contratos (puertos)
│   └── schemas/document_schemas.py # schemas Pydantic por tipo
├── infrastructure/
│   ├── ocr/
│   │   ├── pdf_validator.py        # validacion + correccion de orientacion
│   │   └── docling_adapter.py      # OCR con estrategia adaptativa
│   ├── llm/ollama_qwen_adapter.py  # adaptador LLM con prompts por tipo
│   ├── regex/regex_heuristic_adapter.py  # extractor regex determinista
│   ├── storage/file_adapters.py    # persistencia .md y .json
│   └── logging_setup.py            # logging estructurado
├── application/
│   ├── pipeline.py                 # orquestador con anti-alucinacion
│   └── validator.py                # validacion Pydantic
├── tests/unit/                     # 56 pruebas unitarias
└── data/
    ├── input/                      # AQUI van los PDFs a procesar
    ├── output/
    │   ├── raw_text/               # texto crudo extraido (.md)
    │   └── json_results/           # resultado final (.json)
    └── logs/                       # logs estructurados
```

## Flujo del Pipeline

```
PDF de entrada
    |
    v
[1] Validacion: tamaño, paginas, tipo MIME
    |
    v
[2] Correccion silenciosa de orientacion
    |
    v
[3] OCR adaptativo por tipo:
    - INE/Acta: Docling normal
    - CURP: Docling + OCR forzado de zona superior (pytesseract)
    - Pasaporte: Docling + OCR alternativo combinado
    - Si Docling extrae poco: multi-zona o pytesseract fallback
    |
    v
[4] Deteccion de tipo de documento por patrones
    |
    v
[5] Extraccion de campos: regex deterministico
    |
    v
[6] LLM enriquece y completa el resto
    |
    v
[7] Fusion: LLM tiene prioridad, regex llena nulls
    |
    v
[8] ANTI-ALUCINACION: cada campo protegido (CURP, clave elector, etc.)
    debe aparecer literalmente en el texto crudo OCR.
    Si no aparece -> se descarta.
    |
    v
[9] Validacion Pydantic del schema
    |
    v
JSON final con metadatos completos
```

## Anti-alucinacion (Critico)

El LLM puede memorizar patrones de su entrenamiento y devolver datos plausibles
pero falsos. Por ejemplo, qwen3:1.7b vio INEs reales y a veces "completa" datos
que no estan en el documento procesado.

Para prevenir esto, el pipeline tiene una capa de validacion que verifica que
cada valor de campos sensibles APAREZCA LITERALMENTE en el texto crudo OCR.
Si no aparece, el valor se reemplaza por null.

Campos protegidos: CURP, clave_elector, estado, municipio, seccion, localidad,
fechas, numeros de pasaporte, folios, codigos de verificacion, etc.

Esto se controla con `ANTI_HALLUCINATION = True` en `config/settings.py`.
**No lo desactives** salvo que sepas exactamente lo que haces.

## Tests

```bash
python -m pytest tests/ -v
```

56 tests, ~98% cobertura del dominio.

## Proximos pasos sugeridos

- Integracion HTTP con Flask (ver TODO_FLASK.md)
- Cache de documentos por hash SHA256
- Procesamiento batch de carpetas
- Expandir reglas regex con mas variaciones regionales
