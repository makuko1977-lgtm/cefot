---
name: watermark-remover
description: Analiza y elimina marcas de agua de PDF propios o autorizados (BORRADOR, CONFIDENCIAL, COPIA NO CONTROLADA, MUESTRA, logotipos de fondo, sellos) sin tocar el resto del contenido, y verifica el resultado con texto y capturas antes/después. Úsala siempre que el usuario quiera quitar, limpiar o eliminar una marca de agua, filigrana, sello o texto de fondo de un PDF, convertir un borrador en versión definitiva, o saber qué marca de agua tiene un PDF, aunque no diga «marca de agua» literalmente.
---

# Eliminación de marcas de agua en PDF

El script `scripts/watermark_remover.py` (solo necesita `pypdf`, y `pypdfium2` para
las capturas) edita los *content streams* del PDF: borra únicamente las
operaciones que dibujan la marca. El resto del documento no se rasteriza ni se
reescribe, así que el texto sigue siendo seleccionable y la calidad no cambia.

## Antes de empezar: autorización

Úsala con documentos propios o del centro: plantillas, borradores ya aprobados,
material docente de CEFOT-2 o PDF cuyo autor autoriza el cambio. Pregunta antes de
seguir si el PDF:

- es de un tercero y está protegido por derechos de autor (manuales comerciales,
  libros, material con licencia), o
- lleva marcas de **clasificación o control** (DIFUSIÓN LIMITADA, CONFIDENCIAL,
  copia numerada, nombre del destinatario). Esas marcas tienen efectos
  administrativos y quitarlas puede contravenir la normativa de seguridad de la
  información, aunque el documento sea interno.

El script **no elude el cifrado**: con un PDF protegido hay que facilitar la
contraseña (`--password`).

## Flujo de trabajo

Define `WR=.claude/skills/watermark-remover/scripts/watermark_remover.py` (ruta
relativa a la raíz del repositorio).

### 1. Analizar (no modifica nada)

```bash
python3 $WR analyze entrada.pdf
```

Devuelve un JSON con:

| Campo | Qué indica |
|---|---|
| `artefactos_watermark` | Bloques `/Artifact /Subtype /Watermark` (Acrobat, Word, etc.). Se eliminan por defecto. |
| `capas_marca_agua` | Capas (OCG) llamadas «Watermark», «Marca de agua»… Se eliminan por defecto. |
| `anotaciones` | Recuento por tipo. `/Watermark` se elimina por defecto; `/Stamp` solo con `--stamps`. |
| `texto_grande_o_girado` | Texto de ≥36 pt o girado, con páginas, tamaño y ángulo. Es el indicio más fiable de una marca hecha con texto normal. |
| `texto_repetido` | Líneas presentes en ≥80 % de las páginas. **Incluye cabeceras y pies legítimos**: no los borres sin confirmarlo. |
| `imagenes_repetidas` | Imágenes en ≥80 % de las páginas: puede ser la marca **o el escudo/logotipo del documento**. |
| `posible_escaneado` | Sin capa de texto y con imágenes: la marca está dentro de la imagen y no se puede quitar limpiamente. |
| `recomendacion` | Qué opciones usar. |

### 2. Elegir las opciones de `remove`

| Caso | Comando |
|---|---|
| Marca estándar (artefacto, capa o anotación) | `remove in.pdf -o out.pdf` |
| Texto de marca (p. ej. «BORRADOR») | `remove in.pdf -o out.pdf --text "BORRADOR"` |
| Varias marcas | `--text "BORRADOR" --text "COPIA NO CONTROLADA"` |
| Sello de anotación | `--stamps` |
| Imagen concreta | `--image /Im3` (nombre que muestra `analyze`) |
| Imagen repetida en todas las páginas | `--repeated-images` (solo si la vista previa confirma que no es un logotipo legítimo) |
| Solo algunas páginas | `--pages 1-3,7` |
| Respetar artefactos y capas | `--keep-artifacts` |

**Cómo funciona `--text`.** Por defecto solo borra un bloque de texto (BT…ET) si
contiene **únicamente** la marca. La comparación ignora mayúsculas, acentos y
espacios, así que también detecta marcas dibujadas letra a letra como
«B O R R A D O R». Gracias a eso, la frase «Este borrador de informe…» del cuerpo
**no** se toca. `--contains` borra cualquier bloque que *contenga* el texto. Es
agresivo y puede llevarse párrafos del cuerpo: úsalo solo si el modo por defecto
no basta y revisa siempre el resultado.

El texto se busca también dentro de los Form XObjects, que es donde Word y
LibreOffice suelen poner la marca (en la cabecera o en un grupo transparente).

### 3. Verificar (obligatorio)

`remove` devuelve un JSON con `eliminado` (recuento por tipo), `paginas`
[antes, después], `caracteres_texto` [antes, después] y `detalle` (qué se borró en
cada página). Comprueba que:

1. El número de páginas no cambia.
2. Los caracteres solo bajan en una cantidad parecida a la longitud de la marca
   multiplicada por el número de páginas. Una caída grande indica que se ha
   borrado contenido legítimo.
3. La comparación visual es correcta:

```bash
python3 $WR preview entrada.pdf -d previas --tag _antes   -p 1,2
python3 $WR preview salida.pdf  -d previas --tag _despues -p 1,2
```

Mira las imágenes con la herramienta de lectura de imágenes. Si `eliminado` está
vacío, el script lo avisa: vuelve a `analyze` y prueba otra opción.

### 4. Entregar

Guarda la salida con un nombre distinto (p. ej. `…_sin_marca.pdf`) y **nunca
sobrescribas el original**. En la respuesta, indica qué se eliminó (tabla con el
tipo y el número de páginas), el resultado de la verificación y cualquier
limitación encontrada.

## Limitaciones (dilas al usuario cuando apliquen)

- **PDF escaneados** o marcas aplanadas en una imagen: no se pueden quitar sin
  editar la imagen. Recomienda conseguir el original digital.
- **Marcas vectorizadas** (texto convertido en trazos): no son texto, así que
  `--text` no las encuentra. Si están en un artefacto o una capa, se eliminan por
  defecto. Si no, comunícalo.
- **Marcas sobre la misma imagen o el mismo bloque que el contenido**: no se
  pueden separar.
- **Firmas digitales**: modificar el PDF **invalida la firma**. Avísalo antes de
  procesar un PDF firmado.
- **PDF/A**: el resultado puede dejar de cumplir la norma. Si hace falta, vuelve a
  validarlo con veraPDF o Acrobat.
