# TODO: Integración Flask (futura)

El pipeline ya está totalmente desacoplado. Para exponer los endpoints
REST al backend Node.js solo hay que agregar UN archivo nuevo sin tocar
nada del dominio ni la infraestructura existente.

## Pasos concretos

### 1. Instalar Flask
```bash
pip install flask>=3.0.0 flask-cors>=4.0.0
```

### 2. Crear `integration/flask_app.py`

```python
from flask import Flask, request, jsonify
from werkzeug.utils import secure_filename
import tempfile, os, uuid
from pathlib import Path

from application.pipeline import DocumentPipeline
from infrastructure.ocr.pdf_validator import PdfValidationError

app = Flask(__name__)
pipeline = DocumentPipeline()

@app.post("/api/v1/documentos/procesa")
def procesar_documento():
    if "archivo" not in request.files:
        return jsonify({"error": "Campo 'archivo' requerido"}), 400

    archivo = request.files["archivo"]
    user_id = request.form.get("user_id", "anonimo")
    doc_id  = request.form.get("doc_id", str(uuid.uuid4()))

    # Guardar temporalmente
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        archivo.save(tmp.name)
        ruta_tmp = Path(tmp.name)

    try:
        resultado = pipeline.process(ruta_tmp, user_id=user_id, doc_id=doc_id)
        return jsonify(resultado), 200
    except PdfValidationError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        return jsonify({"error": "Error interno", "detalle": str(e)}), 500
    finally:
        os.unlink(ruta_tmp)

@app.get("/api/v1/documentos/<doc_id>")
def obtener_documento(doc_id: str):
    resultado = pipeline.obtener_resultado(doc_id)
    if not resultado:
        return jsonify({"error": "Documento no encontrado"}), 404
    return jsonify(resultado), 200

@app.get("/api/v1/documentos/<doc_id>/texto")
def obtener_texto(doc_id: str):
    texto = pipeline.recuperar_texto_crudo(doc_id)
    if texto is None:
        return jsonify({"error": "Texto no encontrado"}), 404
    return jsonify({"doc_id": doc_id, "texto": texto}), 200

@app.get("/api/v1/usuarios/<user_id>/documentos")
def listar_documentos(user_id: str):
    docs = pipeline.listar_documentos_usuario(user_id)
    return jsonify({"user_id": user_id, "documentos": docs}), 200

@app.get("/health")
def health():
    return jsonify(pipeline.health_check()), 200
```

### 3. Lanzar en desarrollo
```bash
FLASK_APP=integration/flask_app.py flask run --port=5001
```

### 4. En producción (cuando aplique)
```bash
# Con gunicorn
pip install gunicorn
gunicorn -w 2 -b 0.0.0.0:5001 integration.flask_app:app
```

## Por qué esto es fácil

El `DocumentPipeline` ya:
- Acepta `Path` o `str` → cualquier mecanismo de upload funciona
- Lanza `PdfValidationError` tipado → mapeo directo a HTTP 422
- Retorna `dict` puro → `jsonify()` directo
- Expone `health_check()` → endpoint `/health` trivial
- Soporta múltiples documentos por usuario por diseño

No hay que cambiar ni una línea del dominio, los schemas, ni los adaptadores.
