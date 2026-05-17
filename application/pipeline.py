"""
application/pipeline.py
Orquestador principal del pipeline de procesamiento.

Etapas:
  1. Validacion + correccion de orientacion
  2. OCR con Docling (con fallbacks multi-zona y pytesseract)
  3. Extraccion hibrida: regex -> LLM enriquecido -> fusion
  4. VALIDACION ANTI-ALUCINACION: cada valor del LLM debe aparecer en el texto crudo
  5. Validacion Pydantic + envelope final
"""
from __future__ import annotations
import logging
import re
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from application.validator import validar_campos
from config.settings import (
    ANTI_HALLUCINATION,
    EXTRACTION_STRATEGY,
    JSON_RESULTS_DIR,
    OLLAMA_HOST,
    OLLAMA_MODEL,
    LLM_TEMPERATURE,
    LLM_TIMEOUT,
    PDF_MAX_PAGES,
    PDF_MAX_SIZE_MB,
    PIPELINE_VERSION,
    RAW_TEXT_DIR,
)
from domain.entities.documento import (
    DocumentoNoSoportadoError,
    DocumentoIdentidad,
    ResultadoProcesamiento,
    TipoDocumento,
)
from infrastructure.llm.ollama_qwen_adapter import OllamaQwenAdapter
from infrastructure.ocr.docling_adapter import DoclingAdapter
from infrastructure.ocr.pdf_validator import PdfValidationError, corregir_orientacion, validar_pdf
from infrastructure.regex.regex_heuristic_adapter import RegexHeuristicAdapter
from infrastructure.storage.file_adapters import JsonFileAdapter, MarkdownFileAdapter

logger = logging.getLogger(__name__)


# Campos que NO pueden alucinarse: deben aparecer literalmente en el texto crudo
# Si el LLM da un valor que no esta en el texto -> se reemplaza por null
_CAMPOS_PROTEGIDOS_CONTRA_ALUCINACION = {
    # INE
    "curp", "clave_elector", "numero_folio", "estado", "municipio",
    "seccion", "localidad", "año_registro", "año_emision", "año_vigencia",
    # Pasaporte
    "numero_pasaporte", "fecha_expedicion", "fecha_caducidad",
    # Acta
    "folio_impresion", "identificador_electronico", "numero_certificado_nac",
    "numero_acta", "fecha_registro", "oficialia", "libro",
    "curp_padre", "curp_madre",
    # CURP
    "folio", "codigo_verificacion",
}


def _normalizar_para_comparacion(texto: str) -> str:
    """Normaliza texto para comparar valor vs texto crudo (case/acentos/espacios/fechas).
    Elimina separadores para que '03/11/2011' y '03 11 2011' sean equivalentes.
    """
    if not texto:
        return ""
    s = unicodedata.normalize("NFKD", str(texto))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[\s\-\.\,\/\|]+", "", s)
    return s.upper()


def _valor_aparece_en_texto(valor: Any, texto_crudo: str, campo: str = "") -> bool:
    """
    True si el valor aparece (normalizado) en el texto crudo.
    Permite tolerancia a separadores, acentos y mayusculas.
    Para fechas (fecha_expedicion, fecha_caducidad), también acepta
    que solo dd/mm aparezca en el texto (cuando el OCR truncó el año).
    """
    if valor is None or not str(valor).strip():
        return True  # null no es alucinacion
    valor_norm = _normalizar_para_comparacion(valor)
    texto_norm = _normalizar_para_comparacion(texto_crudo)
    if valor_norm in texto_norm:
        return True

    # Tolerancia especial para fechas: si el OCR truncó el año,
    # verificar que al menos dd/mm aparezca en el texto
    if campo in ("fecha_expedicion", "fecha_caducidad", "fecha_registro"):
        partes = re.split(r"[/\-\s]", str(valor).strip())
        if len(partes) >= 2:
            dd_mm = _normalizar_para_comparacion(f"{partes[0]}/{partes[1]}")
            if dd_mm and dd_mm in texto_norm:
                return True

    return False


class DocumentPipeline:
    """
    Pipeline principal. Instanciar una vez y reutilizar.
    """

    def __init__(self):
        self._ocr          = DoclingAdapter()
        self._llm          = OllamaQwenAdapter(
            host=OLLAMA_HOST,
            model=OLLAMA_MODEL,
            timeout=LLM_TIMEOUT,
            temperature=LLM_TEMPERATURE,
        )
        self._regex        = RegexHeuristicAdapter()
        self._md_storage   = MarkdownFileAdapter(RAW_TEXT_DIR)
        self._json_storage = JsonFileAdapter(JSON_RESULTS_DIR)

        logger.info("pipeline_inicializado", extra={
            "ocr_disponible":         self._ocr.disponible,
            "llm_disponible":         self._llm.disponible,
            "modelo":                 OLLAMA_MODEL,
            "estrategia":             EXTRACTION_STRATEGY,
            "anti_hallucination":     ANTI_HALLUCINATION,
            "version":                PIPELINE_VERSION,
        })

    # ── Punto de entrada publico ──────────────────────────────────────────────

    def process(
        self,
        ruta_pdf: str | Path,
        user_id: str,
        doc_id: Optional[str] = None,
    ) -> dict:
        inicio   = time.monotonic()
        doc_id   = doc_id or str(uuid.uuid4())
        ruta_pdf = Path(ruta_pdf)

        logger.info("pipeline_inicio", extra={
            "doc_id": doc_id, "user_id": user_id, "archivo": ruta_pdf.name
        })

        # Etapa 1: Validacion + correccion de orientacion
        hash_sha256, num_paginas = self._etapa_validacion(ruta_pdf, doc_id)
        ruta_procesada = self._corregir_orientacion_si_necesario(ruta_pdf, doc_id)

        documento = DocumentoIdentidad(
            ruta_pdf=ruta_procesada,
            user_id=user_id,
            doc_id=doc_id,
            hash_sha256=hash_sha256,
            num_paginas=num_paginas,
        )

        # Etapa 2: OCR
        texto_extraido = self._etapa_ocr(documento)

        if texto_extraido.tipo_detectado == TipoDocumento.DESCONOCIDO:
            raise DocumentoNoSoportadoError()

        ruta_md = self._md_storage.guardar_texto(texto_extraido)
        texto_extraido.ruta_md = ruta_md

        # Etapa 3: Extraccion de campos
        campos, adaptador_usado = self._etapa_extraccion(
            texto=texto_extraido.texto_crudo,
            tipo=texto_extraido.tipo_detectado,
        )

        # Etapa 4: ANTI-ALUCINACION
        # Si un campo protegido tiene un valor que NO esta en el texto crudo,
        # lo descartamos. Esto evita que el LLM invente CURPs, claves de elector,
        # numeros de seccion, etc.
        campos_filtrados = []
        if ANTI_HALLUCINATION:
            campos, campos_filtrados = self._filtrar_alucinaciones(
                campos, texto_extraido.texto_crudo
            )
            if campos_filtrados:
                logger.warning("alucinaciones_detectadas", extra={
                    "doc_id": doc_id, "campos_descartados": campos_filtrados,
                })

        # Etapa 5: Validacion Pydantic + envelope
        campos_validados, errores_validacion = validar_campos(
            campos, texto_extraido.tipo_detectado
        )
        tiempo_ms = round((time.monotonic() - inicio) * 1000)

        resultado = ResultadoProcesamiento(
            doc_id=doc_id,
            user_id=user_id,
            tipo_documento=texto_extraido.tipo_detectado,
            datos=campos_validados,
            ruta_texto_crudo=str(ruta_md),
            adaptador_usado=adaptador_usado,
            pipeline_version=PIPELINE_VERSION,
            timestamp_procesamiento=datetime.utcnow().isoformat(),
            hash_sha256=hash_sha256,
        )

        resultado_dict = resultado.to_dict()
        resultado_dict["metadatos"]["tiempo_procesamiento_ms"] = tiempo_ms
        resultado_dict["metadatos"]["errores_validacion"] = errores_validacion
        if campos_filtrados:
            resultado_dict["metadatos"]["campos_descartados_por_alucinacion"] = campos_filtrados

        self._json_storage.guardar_resultado(resultado_dict, doc_id, user_id)

        logger.info("pipeline_completado", extra={
            "doc_id":              doc_id,
            "tipo":                texto_extraido.tipo_detectado.value,
            "adaptador":           adaptador_usado,
            "tiempo_ms":           tiempo_ms,
            "errores_validacion":  len(errores_validacion),
            "campos_alucinados":   len(campos_filtrados),
        })

        return resultado_dict

    # ── Anti-alucinacion ──────────────────────────────────────────────────────

    def _filtrar_alucinaciones(
        self, campos: dict, texto_crudo: str
    ) -> tuple[dict, list[str]]:
        """
        Para cada campo PROTEGIDO con valor no nulo, verifica que aparezca
        literalmente en el texto crudo. Si no aparece -> se reemplaza por null.
        Retorna (campos_filtrados, lista_de_campos_descartados).
        """
        descartados = []
        resultado = dict(campos)

        for campo, valor in campos.items():
            if campo not in _CAMPOS_PROTEGIDOS_CONTRA_ALUCINACION:
                continue
            if valor is None or not str(valor).strip():
                continue
            if not _valor_aparece_en_texto(valor, texto_crudo, campo):
                resultado[campo] = None
                descartados.append(f"{campo}={valor}")

        return resultado, descartados

    # ── Etapas internas ───────────────────────────────────────────────────────

    def _etapa_validacion(self, ruta: Path, doc_id: str):
        try:
            return validar_pdf(ruta, max_mb=PDF_MAX_SIZE_MB, max_paginas=PDF_MAX_PAGES)
        except PdfValidationError as e:
            logger.error("pipeline_validacion_fallida", extra={
                "doc_id": doc_id, "error": str(e)
            })
            raise

    def _corregir_orientacion_si_necesario(self, ruta_original: Path, doc_id: str) -> Path:
        ruta_corregida = Path(tempfile.gettempdir()) / f"{doc_id}_corregido.pdf"
        try:
            corregida = corregir_orientacion(ruta_original, ruta_corregida)
            if corregida:
                logger.info("orientacion_corregida_silenciosamente",
                            extra={"doc_id": doc_id})
            return ruta_corregida
        except Exception as e:
            logger.warning("orientacion_correccion_fallida",
                           extra={"doc_id": doc_id, "error": str(e)})
            return ruta_original

    def _etapa_ocr(self, documento: DocumentoIdentidad):
        if not self._ocr.disponible:
            raise RuntimeError("Docling no esta instalado. Ejecuta: pip install docling")
        return self._ocr.extraer_texto(documento)

    def _etapa_extraccion(self, texto: str, tipo: TipoDocumento) -> tuple[dict, str]:
        if EXTRACTION_STRATEGY == "regex_first":
            return self._extraer_con_regex(texto, tipo)
        return self._extraer_hibrido(texto, tipo)

    # ── Estrategia hibrida ────────────────────────────────────────────────────

    def _extraer_hibrido(self, texto: str, tipo: TipoDocumento) -> tuple[dict, str]:
        """
        1. Regex extrae lo que puede (determinista, siempre funciona).
        2. Se enriquece el texto con esos campos como anotaciones.
        3. LLM completa y corrige sobre el texto enriquecido.
        4. Fusion: LLM tiene prioridad PERO se rechazan valores claramente rotos.
        """
        campos_regex, _ = self._extraer_con_regex(texto, tipo)

        if not self._llm.disponible:
            logger.warning("llm_no_disponible_usando_regex")
            return campos_regex, self._regex.nombre_adaptador

        if not self._llm.verificar_conexion():
            logger.warning("ollama_no_conectado_usando_regex")
            return campos_regex, self._regex.nombre_adaptador

        texto_enriquecido = self._enriquecer_texto(texto, campos_regex)

        try:
            campos_llm = self._llm.extraer_campos(texto_enriquecido, tipo)

            campos_final = dict(campos_regex)
            for k, v in campos_llm.items():
                if v is None or not str(v).strip():
                    continue
                # Si el regex tiene un valor mejor para nombres, no lo sobreescribas
                # con basura del LLM
                if self._llm_valor_es_basura(k, v):
                    logger.debug("llm_valor_rechazado_basura", extra={
                        "campo": k, "valor": str(v)[:60]
                    })
                    continue
                campos_final[k] = v

            logger.info("llm_hibrido_ok", extra={
                "regex_campos": sum(1 for v in campos_regex.values() if v),
                "llm_campos":   sum(1 for v in campos_llm.values() if v),
                "final_campos": sum(1 for v in campos_final.values() if v),
            })
            return campos_final, self._llm.nombre_adaptador

        except Exception as e:
            logger.warning("llm_fallo_usando_regex", extra={"error": str(e)})
            return campos_regex, self._regex.nombre_adaptador

    @staticmethod
    def _llm_valor_es_basura(campo: str, valor: Any) -> bool:
        """
        Detecta si el valor del LLM es claramente basura/etiqueta capturada por error.
        Estos casos suelen pasar cuando el LLM lee mal una tabla y captura la etiqueta
        en vez del valor (ej. 'Nombre(s): Segundo Apellido: MUJER').
        """
        if valor is None:
            return False
        s = str(valor).strip()
        if not s:
            return True
        # Contiene palabras-etiqueta que NUNCA deberian ser un valor
        ETIQUETAS_BASURA = [
            "Nombre(s)", "Primer Apellido", "Segundo Apellido",
            "Sexo:", "Fecha de Nacimiento", "Lugar de Nacimiento",
            "Nacionalidad:", "CURP:", "MUJER", "HOMBRE",
        ]
        # Si el valor TIENE etiquetas + datos mezclados (no es solo el dato), es basura
        for etiqueta in ETIQUETAS_BASURA:
            if etiqueta in s and len(s) < len(etiqueta) + 30:
                # tiene etiqueta y poco contenido extra -> claramente captura mala
                return True
        # Empieza con caracteres raros tipo "(s)" o ":"
        if re.match(r"^[\(\):,\.\-]", s):
            return True
        return False

    def _enriquecer_texto(self, texto: str, campos_regex: dict) -> str:
        """Anade al texto las anotaciones del regex como contexto para el LLM."""
        conocidos = {k: v for k, v in campos_regex.items() if v is not None}
        if not conocidos:
            return texto

        lineas = [
            "",
            "=== CAMPOS YA IDENTIFICADOS POR ANALISIS PREVIO ===",
            "(Usa estos valores como referencia)",
        ]
        for k, v in conocidos.items():
            lineas.append(f"{k}: {v}")

        return texto + "\n".join(lineas)

    def _extraer_con_regex(self, texto: str, tipo: TipoDocumento) -> tuple[dict, str]:
        campos = self._regex.extraer_campos(texto, tipo)
        return campos, self._regex.nombre_adaptador

    # ── Utilidades publicas ───────────────────────────────────────────────────

    def health_check(self) -> dict:
        return {
            "status":                "ok",
            "pipeline_version":      PIPELINE_VERSION,
            "ocr_disponible":        self._ocr.disponible,
            "llm_disponible":        self._llm.disponible and self._llm.verificar_conexion(),
            "modelo_llm":            OLLAMA_MODEL,
            "estrategia_extraccion": EXTRACTION_STRATEGY,
            "anti_hallucination":    ANTI_HALLUCINATION,
        }

    def recuperar_texto_crudo(self, doc_id: str) -> Optional[str]:
        return self._md_storage.recuperar_texto(doc_id)

    def obtener_resultado(self, doc_id: str) -> Optional[dict]:
        return self._json_storage.obtener_resultado(doc_id)

    def listar_documentos_usuario(self, user_id: str) -> list[dict]:
        return self._json_storage.listar_documentos_usuario(user_id)
