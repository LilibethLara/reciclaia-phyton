# =============================================================================
#  ReciclaIA - Sistema Inteligente de Clasificación de Residuos por Voz
#  Proyecto: Grupo 5 - Universidad Santiago de Cali
#  Orientado al cumplimiento del ODS 12 / Resolución 2184 de 2019 (Colombia)
#  Tecnologías: Python · Vosk (ASR) · pyttsx3 (TTS) · sounddevice
# =============================================================================

# ── Bibliotecas estándar ──────────────────────────────────────────────────────
import queue          # Cola FIFO para pasar bloques de audio entre hilos
import json           # Parseo de la respuesta JSON que devuelve Vosk
import unicodedata    # Normalización Unicode para eliminar tildes y acentos
import sys            # Acceso a sys.exit() para salir limpiamente
import base64         # Codifica texto para pasarlo seguro a PowerShell
import subprocess     # Ejecuta el sintetizador de voz nativo de Windows

# ── Bibliotecas de terceros ──────────────────────────────────────────────────
import sounddevice as sd          # Captura de audio desde el micrófono
from vosk import Model, KaldiRecognizer  # Motor de reconocimiento de voz offline
import pyttsx3                    # Síntesis de texto a voz (Text-To-Speech)


# =============================================================================
#  SECCIÓN 1: CONFIGURACIÓN GLOBAL
#  Se inicializan todos los componentes que se usan durante toda la ejecución.
# =============================================================================

# Carga el modelo de Vosk desde la carpeta "model" (debe existir en el mismo
# directorio que este script). El modelo debe ser el español: vosk-model-es-*
modelo_vosk = Model("model")

# KaldiRecognizer convierte los frames de audio PCM a texto.
# El segundo argumento (16000) es la frecuencia de muestreo en Hz; debe
# coincidir exactamente con la que usa sounddevice al capturar el micrófono.
reconocedor = KaldiRecognizer(modelo_vosk, 16000)

# Cola thread-safe que recibe bloques de bytes de audio desde el callback
# de sounddevice y los entrega al hilo principal de reconocimiento.
q = queue.Queue()

# Inicializa el motor de síntesis de voz pyttsx3.
engine = pyttsx3.init()

# Ajusta la velocidad de habla (palabras por minuto).
# 150 es natural; 120-130 es más lento y claro para entornos ruidosos.
engine.setProperty("rate", 145)

# Ajusta el volumen: 0.0 (silencio) → 1.0 (máximo).
engine.setProperty("volume", 1.0)

# Intenta seleccionar una voz en español para que la síntesis suene correcta.
# Si no encuentra ninguna en español, usa la voz predeterminada del sistema.
voces_disponibles = engine.getProperty("voices")
for voz in voces_disponibles:
    # Filtra por idioma: "es" cubre es-ES, es-MX, es-CO, etc.
    if "es" in voz.id.lower() or "spanish" in voz.name.lower():
        engine.setProperty("voice", voz.id)
        break  # Usa la primera voz en español que encuentre


# =============================================================================
#  SECCIÓN 2: FUNCIÓN AUXILIAR DE HABLA
#  Centraliza toda salida de audio del sistema para facilitar cambios futuros.
# =============================================================================

def hablar(texto: str) -> None:
    """
    Convierte una cadena de texto en audio usando pyttsx3 y lo reproduce
    de forma bloqueante (espera a que termine antes de continuar).

    Args:
        texto (str): Mensaje que el sistema debe pronunciar al usuario.
    """
    print(f"🔊 IA: {texto}")  # También imprime en consola para depuración

    try:
        hablar_con_windows(texto)
    except Exception as error_windows:
        print(
            f"⚠️  Voz nativa de Windows no disponible: {error_windows}. "
            "Intentando con pyttsx3...",
            file=sys.stderr,
        )
        try:
            engine.say(texto)
            engine.runAndWait()  # Bloquea hasta que el audio termina de reproducirse
        except Exception as error_pyttsx3:
            print(
                f"❌ No se pudo reproducir la voz: {error_pyttsx3}",
                file=sys.stderr,
            )


def hablar_con_windows(texto: str) -> None:
    """
    Pronuncia el texto usando System.Speech, el sintetizador nativo de Windows.
    Selecciona una voz en español si está instalada.
    """
    texto_b64 = base64.b64encode(texto.encode("utf-8")).decode("ascii")
    comando = (
        f"$texto = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{texto_b64}')); "
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$v = $s.GetInstalledVoices() | "
        "Where-Object { $_.VoiceInfo.Culture.Name -like 'es-*' } | "
        "Select-Object -First 1; "
        "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
        "$s.Volume = 100; "
        "$s.Rate = -1; "
        "$s.Speak($texto); "
        "$s.Dispose();"
    )
    resultado = subprocess.run(
        ["powershell", "-NoProfile", "-Command", comando],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if resultado.returncode != 0:
        raise RuntimeError(resultado.stderr.strip() or "System.Speech falló")


# =============================================================================
#  SECCIÓN 3: NORMALIZACIÓN DE TEXTO
#  Elimina tildes y convierte a minúsculas para hacer el clasificador robusto
#  ante variaciones como "plástico" vs "plastico" o "BOTELLA" vs "botella".
# =============================================================================

def normalizar(texto: str) -> str:
    """
    Elimina tildes/acentos y convierte el texto a minúsculas.

    Ejemplo:
        normalizar("Cáscara de Plátano") → "cascara de platano"

    Args:
        texto (str): Texto original con posibles tildes y mayúsculas.

    Returns:
        str: Texto limpio, en minúsculas y sin caracteres diacríticos.
    """
    # NFD descompone los caracteres acentuados en carácter base + diacrítico.
    # Mn (Mark, Nonspacing) filtra los diacríticos resultantes.
    texto_nfd = unicodedata.normalize("NFD", texto)
    sin_tildes = "".join(c for c in texto_nfd if unicodedata.category(c) != "Mn")
    return sin_tildes.lower().strip()


# =============================================================================
#  SECCIÓN 4: BASE DE CONOCIMIENTO DE RESIDUOS
#
#  Estructura: lista de diccionarios, uno por categoría de residuo.
#  Cada categoría contiene:
#   - "tipo"      : identificador interno de la categoría.
#   - "sinonimos" : lista de 50 palabras/frases clave que el usuario puede decir.
#   - "caneca"    : nombre oficial de la caneca (Resolución 2184 de 2019).
#   - "color"     : color de la caneca según la normativa colombiana.
#   - "respuesta" : texto que el sistema pronunciará al usuario.
#
#  Los sinónimos cubren términos formales, coloquiales y regionales del
#  español colombiano, permitiendo un lenguaje flexible y natural.
# =============================================================================

base_residuos = [

    # ─────────────────────────────────────────────────────────────────────────
    # ♻️  CATEGORÍA 1: APROVECHABLES
    #     Caneca BLANCA según Resolución 2184 de 2019
    #     Incluye: plásticos limpios, papel, cartón, vidrio, metales.
    # ─────────────────────────────────────────────────────────────────────────
    {
        "tipo": "aprovechables",
        "color": "blanca",
        "caneca": "caneca blanca de aprovechables",
        "sinonimos": [
            # Plásticos y envases
            "botella",
            "botella plastica",
            "botella de agua",
            "botella de gaseosa",
            "botella de jugo",
            "plastico",
            "plastico duro",
            "plastico rigido",
            "envase",
            "envase vacio",
            "envase plastico",
            "bolsa limpia",
            "bolsa plastica limpia",
            "empaque limpio",
            "pet",
            "polietileno",
            "tapa",
            "tapon",
            "tarro plastico",
            "garrafon",
            # Metales y latas
            "lata",
            "lata de gaseosa",
            "lata de cerveza",
            "lata de atun",
            "lata de sardina",
            "lata de conserva",
            "aluminio",
            "metal",
            "acero",
            "envase metalico",
            # Papel y cartón
            "papel",
            "papel limpio",
            "hoja",
            "hoja de papel",
            "cuaderno",
            "cuaderno viejo",
            "revista",
            "periodico",
            "periodico viejo",
            "carton",
            "caja",
            "caja de carton",
            "empaque de carton",
            "tetrapak",
            "tetra pak",
            "caja de leche",
            # Vidrio
            "vidrio",
            "frasco",
            "botella de vidrio",
            "frasco de vidrio",
            "tarro de vidrio",
        ],
        "respuesta": (
            "Debes depositarlo en la caneca blanca de aprovechables. "
            "Recuerda que debe estar limpio y seco."
        ),
    },

    # ─────────────────────────────────────────────────────────────────────────
    # 🌿  CATEGORÍA 2: ORGÁNICOS APROVECHABLES
    #     Caneca VERDE según Resolución 2184 de 2019
    #     Incluye: restos de comida, frutas, verduras, residuos vegetales.
    # ─────────────────────────────────────────────────────────────────────────
    {
        "tipo": "organicos",
        "color": "verde",
        "caneca": "caneca verde de orgánicos aprovechables",
        "sinonimos": [
            # Restos de comida general
            "comida",
            "comida podrida",
            "restos de comida",
            "sobras",
            "sobras de comida",
            "sobras de almuerzo",
            "sobras de cena",
            "alimento",
            "alimentos",
            "desecho organico",
            "residuo organico",
            # Frutas y cáscaras
            "fruta",
            "fruta podrida",
            "cascara",
            "cascara de fruta",
            "cascara de platano",
            "cascara de banano",
            "cascara de naranja",
            "cascara de mango",
            "cascara de papaya",
            "cascara de sandia",
            "cascara de limon",
            "cascara de maracuya",
            "piel de fruta",
            # Verduras y vegetales
            "verdura",
            "verduras",
            "verduras danadas",
            "vegetal",
            "vegetales",
            "ensalada",
            # Proteínas y cocidos
            "arroz",
            "arroz sobrante",
            "carne",
            "carne podrida",
            "pollo",
            "hueso",
            "pescado",
            "huevo",
            # Panadería
            "pan",
            "pan viejo",
            "pan duro",
            # Bebidas y infusiones
            "cafe molido",
            "café molido",
            "borra de cafe",
            "bolsa de te",
            # Residuos de jardín
            "hoja seca",
            "pasto",
            "hierba",
            "flor",
            "cascara de huevo",
        ],
        "respuesta": (
            "Debes depositarlo en la caneca verde de orgánicos aprovechables. "
            "Estos residuos se convierten en compost o biogás."
        ),
    },

    # ─────────────────────────────────────────────────────────────────────────
    # 🚫  CATEGORÍA 3: NO APROVECHABLES
    #     Caneca NEGRA según Resolución 2184 de 2019
    #     Incluye: residuos sanitarios, contaminados, icopor, colillas.
    # ─────────────────────────────────────────────────────────────────────────
    {
        "tipo": "no_aprovechables",
        "color": "negra",
        "caneca": "caneca negra de no aprovechables",
        "sinonimos": [
            # Residuos sanitarios personales
            "papel higienico",
            "papel de bano",
            "servilleta",
            "servilleta sucia",
            "panal",
            "panal desechable",
            "toalla higienica",
            "toalla femenina",
            "protector diario",
            "tapon higienico",
            "panuelo desechable",
            "panuelo usado",
            # Elementos de protección
            "tapabocas",
            "tapabocas usado",
            "guante desechable",
            "guante usado",
            # Tabaco
            "colilla",
            "colilla de cigarrillo",
            "colilla de cigarro",
            "cigarrillo",
            "cigarro",
            # Icopor y espumas
            "icopor",
            "espuma",
            "unicel",
            "vaso de icopor",
            "plato de icopor",
            # Empaques sucios o contaminados
            "empaque sucio",
            "empaque contaminado",
            "bolsa sucia",
            "bolsa contaminada",
            "plastico sucio",
            "papel sucio",
            "papel encerado",
            "papel aluminio sucio",
            "envoltura sucia",
            # Residuos de cuidado personal
            "copito",
            "hisopo",
            "curita",
            "vendaje",
            "aposito",
            "algodon usado",
            # Otros no reciclables
            "ceramica",
            "loza rota",
            "vidrio contaminado",
            "residuo sanitario",
            "desecho no reciclable",
            "basura",
        ],
        "respuesta": (
            "Debes depositarlo en la caneca negra de no aprovechables. "
            "Este residuo no puede reciclarse ni reutilizarse."
        ),
    },
]


# =============================================================================
#  SECCIÓN 5: MOTOR DE CLASIFICACIÓN
#  Compara el texto reconocido contra todos los sinónimos registrados en
#  la base de conocimiento y retorna la respuesta de la categoría coincidente.
# =============================================================================

def clasificar(texto: str) -> str:
    """
    Determina en qué caneca debe depositarse el residuo mencionado por el
    usuario, buscando coincidencias entre el texto reconocido y los sinónimos
    definidos en `base_residuos`.

    El proceso de búsqueda:
        1. Normaliza el texto (elimina tildes, convierte a minúsculas).
        2. Recorre cada categoría de la base de conocimiento.
        3. Para cada sinónimo de la categoría, verifica si está contenido
        dentro del texto del usuario (búsqueda por subcadena).
        4. Si hay coincidencia, devuelve la respuesta de esa categoría.
        5. Si no hay coincidencia, devuelve un mensaje de ayuda genérico.

    Args:
        texto (str): Texto transcrito por Vosk desde el audio del usuario.

    Returns:
        str: Mensaje con la indicación de la caneca correcta, o mensaje
            solicitando que el usuario repita el residuo.
    """
    texto_normalizado = normalizar(texto)

    for categoria in base_residuos:
        for sinonimo in categoria["sinonimos"]:
            # Normaliza también el sinónimo para comparación justa
            if normalizar(sinonimo) in texto_normalizado:
                return categoria["respuesta"]

    # No se encontró ninguna coincidencia
    return (
        "No reconocí ese residuo. Por favor, intenta describirlo de otra manera. "
        "Por ejemplo, di: botella, cáscara de fruta o papel higiénico."
    )


# =============================================================================
#  SECCIÓN 6: CAPTURA DE AUDIO (CALLBACK)
#  sounddevice llama a esta función en un hilo separado cada vez que
#  el micrófono llena un bloque de audio. El callback es breve para no
#  bloquear el hilo de audio: solo pone los bytes en la cola.
# =============================================================================

def callback_audio(indata, frames, time, status) -> None:
    """
    Función de callback invocada automáticamente por sounddevice cuando hay
    datos de audio disponibles desde el micrófono.

    Args:
        indata  : Array con las muestras de audio capturadas.
        frames  : Número de frames de audio en este bloque.
        time    : Información de timestamps del bloque.
        status  : Flags de estado (ej. overflow o underflow de audio).
    """
    if status:
        # Imprime advertencias de audio (ej. "input overflow") sin detener el programa
        print(f"⚠️  Advertencia de audio: {status}", file=sys.stderr)

    # Convierte el array NumPy a bytes crudos y los coloca en la cola
    q.put(bytes(indata))


# =============================================================================
#  SECCIÓN 7: BUCLE PRINCIPAL DE ESCUCHA Y RECONOCIMIENTO
#  Abre el stream de micrófono, procesa bloques de audio continuamente
#  y activa el clasificador cuando Vosk completa una utterance.
# =============================================================================

def escuchar() -> None:
    """
    Inicia el stream de audio del micrófono y entra en un bucle infinito de
    escucha → transcripción → clasificación → respuesta.

    El flujo completo de cada interacción:
        1. sounddevice captura audio del micrófono en tiempo real.
        2. Los bloques de audio llegan a `callback_audio` y se encolan.
        3. KaldiRecognizer.AcceptWaveform() acumula bloques y detecta
        cuándo el usuario terminó de hablar (silencio prolongado).
        4. Se extrae el texto transcrito del resultado JSON de Vosk.
        5. Se verifica si el usuario quiere salir del programa.
        6. `clasificar()` busca la caneca correcta para el residuo.
        7. `hablar()` pronuncia la respuesta en voz alta.

    Para salir del programa, el usuario puede decir: "salir", "terminar"
    o "cerrar".
    """
    print("=" * 60)
    print("   ♻️  ReciclaIA - Clasificador de Residuos por Voz")
    print("=" * 60)
    print("🎤  Sistema listo. Habla el nombre del residuo.")
    print("    (Di 'salir' o 'terminar' para cerrar el programa)")
    print("-" * 60)

    hablar(
        "Hola, soy ReciclaIA. "
        "Dime qué residuo tienes y te digo en qué caneca debes depositarlo."
    )

    # RawInputStream entrega bytes int16 sin procesar, que es lo que Vosk espera.
    # blocksize=8000 equivale a 0.5 segundos de audio a 16 kHz → buena latencia.
    with sd.RawInputStream(
        samplerate=16000,
        blocksize=8000,
        dtype="int16",
        channels=1,
        callback=callback_audio,
    ):
        while True:
            # Bloquea hasta que haya un bloque disponible en la cola
            datos = q.get()

            # AcceptWaveform devuelve True cuando detecta el fin de una utterance
            if reconocedor.AcceptWaveform(datos):
                resultado = json.loads(reconocedor.Result())
                texto_reconocido = resultado.get("text", "").strip()

                # Ignora resultados vacíos (silencio o ruido sin palabras)
                if not texto_reconocido:
                    continue

                print(f"\n👤 Usuario: {texto_reconocido}")

                # ── Comando de salida ────────────────────────────────────────
                # Permite terminar el programa de forma verbal y ordenada
                palabras_salida = {"salir", "terminar", "cerrar", "apagar", "parar"}
                if any(normalizar(p) in normalizar(texto_reconocido) for p in palabras_salida):
                    hablar("Hasta luego. Recuerda separar bien tus residuos. ¡Adiós!")
                    print("\n✅ Programa finalizado por el usuario.")
                    break  # Sale del bucle y cierra el stream de audio

                # ── Clasificación y respuesta ────────────────────────────────
                respuesta = clasificar(texto_reconocido)
                hablar(respuesta)


# =============================================================================
#  SECCIÓN 8: PUNTO DE ENTRADA
#  Ejecuta el sistema solo si este archivo es el script principal,
#  no cuando se importa como módulo desde otro archivo Python.
# =============================================================================

if __name__ == "__main__":
    try:
        escuchar()
    except KeyboardInterrupt:
        # Captura Ctrl+C para cerrar el programa de forma limpia
        print("\n\n⛔ Programa detenido con Ctrl+C.")
        hablar("Programa detenido. Hasta pronto.")
    except Exception as error:
        # Captura errores inesperados (ej. modelo no encontrado, micrófono no disponible)
        print(f"\n❌ Error crítico: {error}")
        print("   Verifica que la carpeta 'model' existe y el micrófono está conectado.")

