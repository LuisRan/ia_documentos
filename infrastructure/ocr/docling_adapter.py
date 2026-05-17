"""
infrastructure/ocr/docling_adapter.py

Estrategia de OCR mejorada por tipo de documento:

1. Docling normal -> texto base
2. Si es CURP -> SIEMPRE forzar OCR pytesseract sobre la zona superior
                 (la zona util es la imagen embebida en el tercio superior;
                  el resto es la carta del Secretario, basura para extraer)
3. Si es Pasaporte -> Docling produce columnas mezcladas, intenta tambien
                      pytesseract para tener un texto alternativo
4. Si Docling extrajo < 500 chars -> multi-zona
5. Si despues de todo aun < 300 chars -> pytesseract de toda la pagina
6. Lazy loading: Docling solo se importa cuando se procesa el primer PDF
"""
from __future__ import annotations
import importlib.util
import logging
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Optional

from domain.entities.documento import DocumentoIdentidad, TextoExtraido, TipoDocumento
from domain.ports.interfaces import IOcrPort

logger = logging.getLogger(__name__)


# Patrones textuales para clasificar tipo de documento
_PATRONES_TIPO: dict[TipoDocumento, list[str]] = {
    TipoDocumento.INE: [
        r"CREDENCIAL PARA VOTAR",
        r"INSTITUTO NACIONAL ELECTORAL",
        r"CLAVE DE ELECTOR",
    ],
    TipoDocumento.PASAPORTE: [
        r"PASAPORTE",
        r"PASSPORT",
        r"SECRETAR[IÍ]A DE RELACIONES EXTERIORES",
    ],
    TipoDocumento.ACTA_NACIMIENTO: [
        r"ACTA DE NACIMIENTO",
        r"REGISTRO CIVIL",
    ],
    TipoDocumento.CURP: [
        r"CLAVE [ÚU]NICA DE REGISTRO DE POBLACI[ÓO]N",
        r"CONSTANCIA DE LA CLAVE",
        r"TRAMITE GRATUITO",
        r"TR[ÁA]MITE GRATUITO",
        r"TELCURP",
        r"CURP CERTIFICADA",
        r"DERECHO A LA IDENTIDAD",
        r"DATOS PERSONALES.*BASE DE DATOS NACIONAL",
        r"RENAPO",
    ],
}


class DoclingAdapter(IOcrPort):
    """OCR con estrategia hibrida adaptada por tipo de documento."""

    def __init__(self):
        # Lazy loading - solo verificar si esta instalado
        self._DocumentConverter = None
        self._docling_available = importlib.util.find_spec("docling") is not None
        if not self._docling_available:
            logger.warning("docling no instalado")

        self._pytesseract = None
        self._pytesseract_available = importlib.util.find_spec("pytesseract") is not None

        try:
            from PIL import Image
            self._Image = Image
            self._pil_available = True
        except ImportError:
            self._pil_available = False

    @property
    def disponible(self) -> bool:
        return self._docling_available

    # ── Punto de entrada ──────────────────────────────────────────────────────

    def extraer_texto(self, documento: DocumentoIdentidad) -> TextoExtraido:
        if not self._docling_available:
            raise RuntimeError("Docling no esta instalado. Ejecuta: pip install docling")

        logger.info("ocr_inicio", extra={"doc_id": documento.doc_id})

        # Paso 1: Docling normal sobre todo el documento
        texto_docling = self._extraer_con_docling(documento.ruta_pdf)
        texto_docling = self._normalizar(texto_docling)

        # Paso 2: detectar tipo con lo que tenemos
        tipo = self.detectar_tipo(texto_docling)

        # Si Docling no detecto tipo, intentar OCR de toda la primera pagina
        # (puede ser que Docling no haya extraido los headers identificadores)
        if tipo == TipoDocumento.DESCONOCIDO and self._pytesseract_available:
            logger.info("ocr_tipo_no_detectado_intentando_pytesseract_inicial",
                        extra={"doc_id": documento.doc_id})
            texto_tess_inicial = self._ocr_pagina_completa(documento.ruta_pdf)
            if texto_tess_inicial:
                tipo = self.detectar_tipo(texto_docling + "\n" + texto_tess_inicial)
                if tipo != TipoDocumento.DESCONOCIDO:
                    texto_docling = self._normalizar(texto_docling + "\n\n" + texto_tess_inicial)
                    logger.info("ocr_tipo_recuperado_con_pytesseract", extra={
                        "doc_id": documento.doc_id, "tipo": tipo.value,
                    })

        # Paso 3: estrategia especifica por tipo
        texto_final = texto_docling

        if tipo == TipoDocumento.CURP:
            # Para CURP: la zona util (clave, nombre, folio, entidad) viene
            # como imagen embebida que Docling NO procesa. Estrategia:
            # 1. Intentar OCR de la zona superior con pdf2image+pytesseract
            # 2. Si falla (poppler no instalado), extraer imagen embebida del PDF
            texto_curp = self._ocr_zona(documento.ruta_pdf, top_pct=0.0, bottom_pct=0.40)
            if not texto_curp:
                # Fallback: extraer imagen embebida directamente del PDF con pypdf
                texto_curp = self._ocr_imagen_embebida_pdf(documento.ruta_pdf)
            if texto_curp:
                logger.info("ocr_curp_zona_superior_ok", extra={
                    "doc_id": documento.doc_id,
                    "chars_zona": len(texto_curp),
                })
                texto_final = self._normalizar(texto_curp + "\n\n" + texto_docling)

        elif tipo == TipoDocumento.INE:
            # Para INE: Docling extrae bien la zona superior (nombre, domicilio,
            # fecha nacimiento) pero a menudo OMITE la zona inferior donde estan
            # CURP, clave de elector, estado, municipio, seccion, vigencia, etc.
            # Forzamos OCR de la mitad inferior + tercio derecho (donde esta sexo).
            texto_ine_inf = self._ocr_zona(documento.ruta_pdf, top_pct=0.40, bottom_pct=1.00)
            texto_ine_der = self._ocr_zona(documento.ruta_pdf, top_pct=0.0, bottom_pct=0.50,
                                            left_pct=0.55, right_pct=1.0)
            extras = []
            if texto_ine_inf and len(texto_ine_inf) > 30:
                extras.append(texto_ine_inf)
            if texto_ine_der and len(texto_ine_der) > 10:
                extras.append(texto_ine_der)
            if extras:
                logger.info("ocr_ine_zonas_extra_ok", extra={
                    "doc_id": documento.doc_id,
                    "zonas_capturadas": len(extras),
                })
                texto_final = self._normalizar(texto_docling + "\n\n" + "\n\n".join(extras))

        elif tipo == TipoDocumento.PASAPORTE:
            # Para Pasaporte: Docling lia los layouts en columnas.
            # OCR clasico da una version mas lineal aunque tambien con ruido.
            # Combinar ambos textos da mas oportunidad al regex/LLM de encontrar
            # los datos correctos.
            texto_tess = self._ocr_pagina_completa(documento.ruta_pdf)
            if texto_tess and len(texto_tess) > 100:
                texto_final = self._normalizar(texto_docling + "\n\n=== OCR ALTERNATIVO ===\n" + texto_tess)
                logger.info("ocr_pasaporte_combinado", extra={
                    "doc_id": documento.doc_id,
                    "docling_chars": len(texto_docling),
                    "tesseract_chars": len(texto_tess),
                })

        # Paso 4: si TODAVIA es muy poco, multi-zona como ultima tentativa
        if len(texto_final) < 500 and self._pil_available:
            logger.info("ocr_intentando_multizona", extra={"doc_id": documento.doc_id})
            texto_mz = self._extraer_multizona(documento.ruta_pdf)
            if texto_mz and len(texto_mz) > len(texto_final):
                texto_final = self._normalizar(texto_mz)

        # Paso 5: ultima opcion - pytesseract toda la pagina
        if len(texto_final) < 300 and self._pytesseract_available:
            logger.info("ocr_fallback_pytesseract", extra={"doc_id": documento.doc_id})
            texto_t = self._ocr_pagina_completa(documento.ruta_pdf)
            if texto_t and len(texto_t) > len(texto_final):
                texto_final = self._normalizar(texto_t)

        # Re-detectar tipo con el texto final (puede haber mejorado)
        tipo_final = self.detectar_tipo(texto_final) if tipo == TipoDocumento.DESCONOCIDO else tipo

        logger.info("ocr_completado", extra={
            "doc_id":         documento.doc_id,
            "tipo_detectado": tipo_final.value,
            "chars":          len(texto_final),
        })

        return TextoExtraido(
            doc_id=documento.doc_id,
            texto_crudo=texto_final,
            tipo_detectado=tipo_final,
        )

    # ── Lazy loaders ──────────────────────────────────────────────────────────

    def _cargar_docling(self) -> bool:
        if self._DocumentConverter is not None:
            return True
        if not self._docling_available:
            return False
        try:
            logger.info("cargando_docling_primera_vez")
            from docling.document_converter import DocumentConverter
            self._DocumentConverter = DocumentConverter
            return True
        except Exception as e:
            logger.error("docling_carga_fallo", extra={"error": str(e)})
            return False

    def _cargar_pytesseract(self) -> bool:
        if self._pytesseract is not None:
            return True
        if not self._pytesseract_available:
            return False
        try:
            import pytesseract
            self._pytesseract = pytesseract
            return True
        except Exception:
            return False

    # ── Estrategia 1: Docling normal ──────────────────────────────────────────

    def _extraer_con_docling(self, ruta_pdf: Path) -> str:
        if not self._cargar_docling():
            return ""
        try:
            converter = self._DocumentConverter()
            result = converter.convert(str(ruta_pdf))
            return result.document.export_to_markdown()
        except Exception as e:
            logger.warning("docling_fallo", extra={"error": str(e)})
            return ""

    # ── Estrategia 2: OCR de zona arbitraria (CURP zona sup, INE zona inf) ────

    def _ocr_zona(
        self,
        ruta_pdf: Path,
        top_pct: float = 0.0,
        bottom_pct: float = 1.0,
        left_pct: float = 0.0,
        right_pct: float = 1.0,
    ) -> Optional[str]:
        """
        Renderiza la primera pagina como imagen, recorta la region indicada
        por porcentajes (0.0-1.0) y le aplica pytesseract.
        """
        if not (self._pil_available and self._cargar_pytesseract()):
            return None

        try:
            from pdf2image import convert_from_path
        except ImportError:
            logger.debug("pdf2image no instalado")
            return None

        try:
            # DPI=200 (no 300) para evitar OOM en Apple M1 con GPUs compartidas
            imagenes = convert_from_path(str(ruta_pdf), first_page=1, last_page=1, dpi=200)
            if not imagenes:
                return None

            img = imagenes[0]
            ancho, alto = img.size
            x0 = int(ancho * left_pct)
            x1 = int(ancho * right_pct)
            y0 = int(alto * top_pct)
            y1 = int(alto * bottom_pct)
            zona = img.crop((x0, y0, x1, y1))

            texto = self._pytesseract.image_to_string(zona, lang="spa+eng")
            return texto if texto.strip() else None
        except Exception as e:
            logger.warning("ocr_zona_fallo", extra={"error": str(e)})
            return None

    # ── Estrategia 3: OCR pagina completa (para pasaporte) ────────────────────

    def _ocr_pagina_completa(self, ruta_pdf: Path) -> Optional[str]:
        """OCR pytesseract sobre toda la primera pagina."""
        if not self._cargar_pytesseract():
            return None
        try:
            from pdf2image import convert_from_path
        except ImportError:
            return None

        try:
            # DPI=200 para evitar OOM en Apple M1. Si pytesseract falla, loggear el error real.
            imagenes = convert_from_path(str(ruta_pdf), first_page=1, last_page=2, dpi=200)
            textos = []
            for img in imagenes[:2]:
                try:
                    t = self._pytesseract.image_to_string(img, lang="spa+eng")
                    if t.strip():
                        textos.append(t)
                except Exception as e_tess:
                    logger.warning("pytesseract_imagen_fallo", extra={"error": str(e_tess)})
                    continue
            return "\n\n".join(textos) if textos else None
        except Exception as e:
            logger.warning(
                "pytesseract_pagina_completa_fallo",
                extra={
                    "error": str(e),
                    "hint": (
                        "Si el error es 'poppler', instala: brew install poppler (macOS) "
                        "o apt-get install poppler-utils (Linux)"
                    ),
                }
            )
            return None

    # ── Estrategia 3b: Extraer imagen embebida del PDF (fallback sin poppler) ──

    def _ocr_imagen_embebida_pdf(self, ruta_pdf: Path) -> Optional[str]:
        """
        Extrae la primera imagen embebida en el PDF usando pypdf y le aplica
        pytesseract. Útil para CURP cuando pdf2image falla por falta de poppler.
        """
        if not (self._pil_available and self._cargar_pytesseract()):
            return None
        try:
            from pypdf import PdfReader
        except ImportError:
            try:
                from PyPDF2 import PdfReader
            except ImportError:
                logger.debug("pypdf no instalado, no se puede extraer imagen embebida")
                return None

        try:
            reader = PdfReader(str(ruta_pdf))
            textos = []
            for page in reader.pages[:1]:  # Solo primera página
                resources = page.get("/Resources", {})
                xobjects = resources.get("/XObject", {})
                if hasattr(xobjects, "get_object"):
                    xobjects = xobjects.get_object()
                for name in list(xobjects.keys())[:3]:  # Max 3 imágenes
                    obj = xobjects[name]
                    if hasattr(obj, "get_object"):
                        obj = obj.get_object()
                    if obj.get("/Subtype") == "/Image":
                        try:
                            data = obj.get_data()
                            from io import BytesIO
                            img = self._Image.open(BytesIO(data))
                            img = img.convert("RGB")
                            t = self._pytesseract.image_to_string(img, lang="spa+eng")
                            if t.strip() and len(t.strip()) > 20:
                                textos.append(t)
                        except Exception as e_img:
                            logger.debug("imagen_embebida_ocr_fallo", extra={"error": str(e_img)})
                            continue
            return "\n\n".join(textos) if textos else None
        except Exception as e:
            logger.warning("ocr_imagen_embebida_fallo", extra={"error": str(e)})
            return None

    # ── Estrategia 4: Multi-zona ──────────────────────────────────────────────

    def _extraer_multizona(self, ruta_pdf: Path) -> Optional[str]:
        if not self._pil_available:
            return None
        try:
            from pdf2image import convert_from_path
        except ImportError:
            return None
        try:
            imagenes = convert_from_path(str(ruta_pdf), first_page=1, last_page=1, dpi=200)
            if not imagenes:
                return None

            img = imagenes[0]
            ancho, alto = img.size
            superior = img.crop((0, 0, ancho, alto // 2))
            inferior = img.crop((0, alto // 2, ancho, alto))

            if not self._cargar_docling():
                return None

            textos = []
            for zona in (superior, inferior):
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                        zona.save(tmp.name)
                        converter = self._DocumentConverter()
                        result = converter.convert(tmp.name)
                        t = result.document.export_to_markdown()
                        if t.strip():
                            textos.append(t)
                except Exception:
                    continue

            return "\n\n".join(textos) if textos else None
        except Exception as e:
            logger.warning("multizona_fallo", extra={"error": str(e)})
            return None

    # ── Deteccion de tipo ─────────────────────────────────────────────────────

    def detectar_tipo(self, texto: str) -> TipoDocumento:
        texto_upper = texto.upper()
        puntuacion: dict[TipoDocumento, int] = {t: 0 for t in TipoDocumento}

        for tipo, patrones in _PATRONES_TIPO.items():
            for patron in patrones:
                if re.search(patron, texto_upper):
                    puntuacion[tipo] += 1

        # Si tanto INE como CURP tienen puntos, gana CURP si tiene "CONSTANCIA"
        # o "TELCURP" (constancia de CURP, no INE)
        if (puntuacion[TipoDocumento.CURP] > 0 and
            re.search(r"CONSTANCIA|TELCURP|TRAMITE GRATUITO", texto_upper)):
            return TipoDocumento.CURP

        mejor = max(puntuacion, key=lambda t: puntuacion[t])
        if puntuacion[mejor] == 0:
            logger.warning("tipo_documento_no_detectado")
            return TipoDocumento.DESCONOCIDO
        return mejor

    # ── Normalizacion ─────────────────────────────────────────────────────────

    @staticmethod
    def _normalizar(texto: str) -> str:
        texto = unicodedata.normalize("NFC", texto)
        texto = "".join(
            c for c in texto
            if unicodedata.category(c)[0] != "C" or c in "\n\t"
        )
        lineas = [re.sub(r" {2,}", " ", linea).strip() for linea in texto.splitlines()]
        resultado = []
        vacias = 0
        for linea in lineas:
            if linea == "":
                vacias += 1
                if vacias <= 1:
                    resultado.append(linea)
            else:
                vacias = 0
                resultado.append(linea)
        return "\n".join(resultado)
