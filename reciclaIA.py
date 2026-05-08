# =============================================================================
#  ReciclaIA - Sistema Inteligente de Clasificación de Residuos por Voz
#  Proyecto: Grupo 5 - Universidad Santiago de Cali
#  Orientado al cumplimiento del ODS 12 / Resolución 2184 de 2019 (Colombia)
#  Tecnologías: Python · Vosk (ASR offline) · System.Speech + pyttsx3 (TTS offline)
#  FUNCIONA 100% SIN INTERNET
# =============================================================================

# ── Bibliotecas estándar de Python ───────────────────────────────────────────
import queue          # Cola FIFO thread-safe para pasar bloques de audio entre hilos
import json           # Parseo del resultado JSON que devuelve Vosk
import unicodedata    # Normalización Unicode: elimina tildes y acentos
import sys            # Acceso a sys.stderr para imprimir advertencias
import time           # Pausas entre operaciones de audio
import base64         # Codifica texto para pasarlo seguro a PowerShell
import subprocess     # Ejecuta el sintetizador de voz nativo de Windows

# ── Bibliotecas de terceros ───────────────────────────────────────────────────
import sounddevice as sd                  # Captura de audio PCM desde el micrófono
from vosk import Model, KaldiRecognizer  # Motor de reconocimiento de voz offline
import pyttsx3                            # Síntesis de texto a voz offline (SAPI5)


# =============================================================================
#  SECCIÓN 1: CONFIGURACIÓN GLOBAL
#  Se inicializan todos los componentes reutilizados durante la ejecución.
# =============================================================================

# Carga el modelo Vosk desde la carpeta "model" (debe tener am/ conf/ graph/ ivector/)
modelo_vosk = Model("model")

# KaldiRecognizer convierte bloques de audio PCM a texto.
# 16000 Hz debe coincidir exactamente con la frecuencia de sounddevice.
reconocedor = KaldiRecognizer(modelo_vosk, 16000)

# Cola thread-safe: el callback deposita bytes de audio aquí
# y el hilo principal los consume para el reconocimiento.
q = queue.Queue()

# Inicializa pyttsx3 con el driver SAPI5 de Windows.
# SAPI5 es el motor de voz nativo de Windows, más estable que el genérico.
engine = pyttsx3.init("sapi5")
engine.setProperty("rate", 150)    # 150 palabras por minuto: velocidad natural
engine.setProperty("volume", 1.0)  # Volumen al máximo

# Busca y selecciona automáticamente la primera voz en español instalada.
# Para instalar voces: Configuración → Hora e idioma → Voz → Agregar voces.
for voz in engine.getProperty("voices"):
    if "es" in voz.id.lower() or "spanish" in voz.name.lower():
        engine.setProperty("voice", voz.id)
        break


# =============================================================================
#  SECCIÓN 2: FUNCIÓN DE SÍNTESIS DE VOZ (TTS)
#
#  Usa primero el sintetizador nativo de Windows. Si no está disponible,
#  usa pyttsx3 como respaldo. La función es bloqueante: espera a que termine
#  la voz antes de volver a escuchar por el micrófono.
# =============================================================================

def hablar(texto: str) -> None:
    """
    Convierte texto a voz y lo reproduce en Windows.

    Proceso:
        1. System.Speech pronuncia el mensaje con una voz de Windows.
        2. Si falla, pyttsx3 intenta reproducirlo como respaldo.
        3. Vacía la cola de audio acumulado durante la reproducción.

    Args:
        texto (str): Mensaje que la IA debe pronunciar al usuario.
    """
    print(f"\n🔊 IA: {texto}\n")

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
            engine.runAndWait()
        except Exception as error_pyttsx3:
            print(
                f"❌ No se pudo reproducir la voz: {error_pyttsx3}",
                file=sys.stderr,
            )

    # Pequeña pausa para que el micrófono no capture el eco de la respuesta
    time.sleep(0.4)

    # Vacía la cola de audio que se acumuló mientras la IA hablaba,
    # para que Vosk no procese el eco de la voz sintetizada
    while not q.empty():
        try:
            q.get_nowait()
        except queue.Empty:
            break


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
#  Elimina tildes y convierte a minúsculas para que el clasificador funcione
#  sin importar cómo pronuncie o escriba el usuario.
# =============================================================================

def normalizar(texto: str) -> str:
    """
    Elimina tildes/acentos y convierte a minúsculas.
    Ejemplo: normalizar("Cáscara de Plátano") → "cascara de platano"

    Args:
        texto (str): Texto con posibles tildes y mayúsculas.

    Returns:
        str: Texto limpio, en minúsculas, sin diacríticos.
    """
    # NFD descompone caracteres acentuados; Mn filtra los diacríticos
    sin_tildes = "".join(
        c for c in unicodedata.normalize("NFD", texto)
        if unicodedata.category(c) != "Mn"
    )
    return sin_tildes.lower().strip()


# =============================================================================
#  SECCIÓN 4: PALABRAS DE ESTADO DEL RESIDUO
#
#  Si el usuario dice que el residuo está SUCIO, CONTAMINADO o USADO,
#  el sistema lo redirige a la caneca negra aunque sea reciclable en limpio.
#  Si menciona que está LIMPIO o VACÍO, se clasifica normalmente.
# =============================================================================

# Indican contaminación → siempre caneca negra si es aprovechable
PALABRAS_SUCIO = {
    "sucio", "sucia", "sucios", "sucias",
    "contaminado", "contaminada", "contaminados", "contaminadas",
    "usado", "usada", "usados", "usadas",
    "manchado", "manchada", "con grasa", "grasoso", "grasosa",
    "con comida", "mojado", "mojada", "roto", "rota",
    "quebrado", "quebrada", "con aceite", "aceitoso", "aceitosa",
    "podrido", "podrida",
}

# Indican que está limpio → clasificar normalmente
PALABRAS_LIMPIO = {
    "limpio", "limpia", "limpios", "limpias",
    "vacio", "vacia", "nuevo", "nueva",
    "sin usar", "enjuagado", "lavado", "lavada",
}


# =============================================================================
#  SECCIÓN 5: BASE DE CONOCIMIENTO DE RESIDUOS
#
#  50 sinónimos por categoría (150 total).
#  Colores según Resolución 2184 de 2019 (Colombia):
#    🤍 BLANCA → Aprovechables (plástico, papel, cartón, vidrio, metal)
#    💚 VERDE  → Orgánicos aprovechables (comida, cáscaras, jardín)
#    🖤 NEGRA  → No aprovechables (sanitarios, contaminados, icopor)
# =============================================================================

base_residuos = [

    # ─────────────────────────────────────────────────────────────────────────
    # 🤍 CANECA BLANCA — APROVECHABLES
    # Materiales reciclables cuando están LIMPIOS y SECOS.
    # ─────────────────────────────────────────────────────────────────────────
    {
        "tipo": "aprovechables",
        "color": "blanca",
        "sinonimos": [
            # Plásticos y envases plásticos
            "botella",           "botella plastica",     "botella de agua",
            "botella de jugo",   "botella de gaseosa",   "botella de refresco",
            "envase",            "envase plastico",      "envase vacio",
            "tarro plastico",    "tarro vacio",          "galon",
            "garrafon",          "bolsa limpia",         "bolsa plastica",
            "bolsa transparente","empaque limpio",       "empaque plastico",
            "pet",               "polietileno",          "tapon",
            "tapa plastica",     "pitillo",              "cuchara plastica",
            # Metales y latas
            "lata",              "lata de gaseosa",      "lata de cerveza",
            "lata de atun",      "lata de sardina",      "lata de conserva",
            "aluminio",          "metal",                "acero",
            "tarro de metal",    "tarro de aluminio",    "envase metalico",
            # Papel y cartón
            "papel",             "papel limpio",         "hoja de papel",
            "cuaderno",          "revista",              "periodico",
            "carton",            "caja de carton",       "caja",
            "tetrapak",          "tetra pak",            "caja de leche",
            # Vidrio
            "vidrio",            "frasco",               "frasco de vidrio",
            "botella de vidrio", "tarro de vidrio",      "vaso de vidrio",
        ],
        "respuesta_normal": (
            "Ese residuo va en la caneca blanca de aprovechables. "
            "Recuerda que debe estar limpio y seco antes de depositarlo."
        ),
        "respuesta_sucio": (
            "Si ese residuo está sucio o contaminado, va en la caneca negra "
            "de no aprovechables, porque ya no puede reciclarse. "
            "Si lo lavas y lo secas bien, ahí sí va en la caneca blanca."
        ),
    },

    # ─────────────────────────────────────────────────────────────────────────
    # 💚 CANECA VERDE — ORGÁNICOS APROVECHABLES
    # Se convierten en compost o biogás. El estado no afecta su clasificación.
    # ─────────────────────────────────────────────────────────────────────────
    {
        "tipo": "organicos",
        "color": "verde",
        "sinonimos": [
            # Restos de comida general
            "comida",            "restos de comida",     "sobras",
            "sobras de comida",  "sobras de almuerzo",   "sobras de cena",
            "alimento",          "desecho organico",     "residuo organico",
            "desperdicio",       "desperdicio de comida","basura organica",
            # Frutas y cáscaras
            "fruta",             "fruta podrida",        "cascara",
            "cascara de fruta",  "cascara de platano",   "cascara de banano",
            "cascara de naranja","cascara de mango",     "cascara de papaya",
            "cascara de limon",  "cascara de sandia",    "cascara de pina",
            "cascara de maracuya","pulpa de fruta",      "semilla de fruta",
            # Verduras y vegetales
            "verdura",           "verduras danadas",     "vegetal",
            "ensalada",          "lechuga",              "tomate danado",
            # Proteínas y cocidos
            "arroz",             "arroz sobrante",       "sopa sobrante",
            "carne sobrante",    "pollo sobrante",       "pescado sobrante",
            "hueso de pollo",    "hueso de res",
            # Panadería
            "pan",               "pan viejo",            "pan duro",
            # Bebidas e infusiones
            "cafe molido",       "borra de cafe",        "bolsa de te",
            # Jardín y orgánicos verdes
            "hoja seca",         "pasto cortado",        "flor seca",
            # Otros orgánicos
            "cascara de huevo",  "huevo podrido",        "galleta vieja",
        ],
        "respuesta_normal": (
            "Ese residuo va en la caneca verde de orgánicos aprovechables. "
            "Con él se puede producir compost o biogás, que ayuda al medio ambiente."
        ),
        "respuesta_sucio": (
            "Ese residuo orgánico igual va en la caneca verde, "
            "ya que se convierte en compost sin importar si está en mal estado."
        ),
    },

    # ─────────────────────────────────────────────────────────────────────────
    # 🖤 CANECA NEGRA — NO APROVECHABLES
    # No se pueden reciclar ni compostar. Siempre van aquí.
    # ─────────────────────────────────────────────────────────────────────────
    {
        "tipo": "no_aprovechables",
        "color": "negra",
        "sinonimos": [
            # Residuos sanitarios
            "papel higienico",   "papel de bano",        "servilleta sucia",
            "servilleta",        "panal",                "panal desechable",
            "toalla higienica",  "toalla femenina",      "protector diario",
            "tapon higienico",   "panuelo desechable",   "panuelo usado",
            # Elementos de protección personal usados
            "tapabocas",         "tapabocas usado",      "guante desechable",
            "guante de latex",   "guante usado",         "cofia",
            # Tabaco
            "colilla",           "colilla de cigarrillo","cigarrillo",
            "cigarro",           "tabaco",
            # Icopor y espumas no reciclables
            "icopor",            "espuma",               "unicel",
            "vaso de icopor",    "plato de icopor",      "bandeja de icopor",
            # Empaques sucios o contaminados
            "empaque sucio",     "bolsa sucia",          "plastico sucio",
            "papel sucio",       "papel encerado",       "papel aluminio sucio",
            "envoltura sucia",   "envoltura de comida",
            # Cuidado personal usado
            "copito",            "hisopo",               "curita",
            "vendaje",           "aposito",              "algodon usado",
            "toallita humeda",   "panito humedo",
            # Otros no reciclables
            "ceramica rota",     "loza rota",            "tierra",
            "polvo",             "basurita",             "residuo sanitario",
        ],
        "respuesta_normal": (
            "Ese residuo va en la caneca negra de no aprovechables. "
            "Este tipo de residuo no puede reciclarse ni reutilizarse."
        ),
        "respuesta_sucio": (
            "Ese residuo va en la caneca negra de no aprovechables, "
            "ya que está contaminado y no puede recuperarse para reciclaje."
        ),
    },
]


# =============================================================================
#  SECCIÓN 6: DETECCIÓN DE ESTADO DEL RESIDUO
# =============================================================================

def detectar_estado(texto_normalizado: str) -> str:
    """
    Detecta si el usuario mencionó que el residuo está sucio o limpio.

    Returns:
        "sucio", "limpio" o "normal" (si no se menciona estado)
    """
    for palabra in PALABRAS_SUCIO:
        if normalizar(palabra) in texto_normalizado:
            return "sucio"
    for palabra in PALABRAS_LIMPIO:
        if normalizar(palabra) in texto_normalizado:
            return "limpio"
    return "normal"


# =============================================================================
#  SECCIÓN 7: MOTOR DE CLASIFICACIÓN
#
#  Lógica de decisión:
#    - Aprovechable + sucio  → caneca negra (no se puede reciclar sucio)
#    - Orgánico (cualquier estado) → caneca verde (se compostan igual)
#    - No aprovechable       → siempre caneca negra
#    - Sin coincidencia      → pide que describa de nuevo
# =============================================================================

def clasificar(texto: str) -> str:
    """
    Determina la caneca correcta para el residuo mencionado,
    considerando también el estado (sucio/limpio/normal).

    Args:
        texto (str): Texto transcrito por Vosk desde el audio del usuario.

    Returns:
        str: Respuesta que la IA pronunciará al usuario.
    """
    texto_n = normalizar(texto)
    estado = detectar_estado(texto_n)

    for categoria in base_residuos:
        for sinonimo in categoria["sinonimos"]:
            if normalizar(sinonimo) in texto_n:
                # Aprovechable sucio → redirige a caneca negra con explicación
                if estado == "sucio" and categoria["tipo"] == "aprovechables":
                    return categoria["respuesta_sucio"]
                # Cualquier otro caso → respuesta normal de la categoría
                return categoria["respuesta_normal"]

    # No se encontró ninguna coincidencia
    return (
        "No reconocí ese residuo. Puedes describirlo de otra forma. "
        "Por ejemplo: botella, cáscara de naranja, papel higiénico, lata o icopor."
    )


# =============================================================================
#  SECCIÓN 8: CALLBACK DE AUDIO
#  sounddevice llama a esta función por cada bloque de audio capturado.
#  Solo encola los bytes; todo el procesamiento ocurre en el hilo principal.
# =============================================================================

def callback_audio(indata, frames, time_info, status) -> None:
    """
    Recibe bloques de audio del micrófono y los encola para procesamiento.

    Args:
        indata    : Array NumPy con las muestras del bloque de audio.
        frames    : Número de frames en el bloque.
        time_info : Timestamps del bloque (no usado aquí).
        status    : Flags de estado (overflow, underflow, etc.).
    """
    if status:
        print(f"⚠️  Audio: {status}", file=sys.stderr)
    q.put(bytes(indata))


# =============================================================================
#  SECCIÓN 9: BUCLE PRINCIPAL DE ESCUCHA
#
#  ESTRATEGIA PARA EVITAR CONFLICTO DE AUDIO EN WINDOWS:
#  El micrófono (sounddevice) y la voz sintetizada nunca están activos
#  al mismo tiempo. El flujo es:
#    1. Abre el micrófono → escucha hasta detectar fin de frase
#    2. CIERRA el micrófono
#    3. Reproduce la respuesta en voz alta
#    4. Vuelve al paso 1
# =============================================================================

def escuchar() -> None:
    """
    Bucle principal del sistema ReciclaIA.
    Alterna entre escuchar (micrófono abierto) y hablar (micrófono cerrado)
    para evitar conflictos de audio en Windows.
    """
    print("=" * 62)
    print("  ♻️   ReciclaIA — Clasificador Inteligente de Residuos")
    print("=" * 62)
    print("  🎤  Habla con total libertad. Describe tu residuo.")
    print("  🔇  Di 'salir' o 'terminar' para cerrar el programa.")
    print("-" * 62)

    # Mensaje de bienvenida ANTES de abrir el micrófono
    hablar(
        "Hola, soy ReciclaIA. "
        "Dime qué residuo tienes y te indico en qué caneca debes depositarlo. "
        "Puedes hablar con total libertad."
    )

    comandos_salida = {
        "salir", "terminar", "cerrar", "apagar",
        "parar", "detener", "adios", "chao", "hasta luego"
    }

    while True:
        texto_reconocido = None

        # ── FASE 1: Escucha con micrófono ABIERTO ────────────────────────────
        # El micrófono se abre, captura UNA frase completa y se CIERRA.
        # Vosk detecta el fin de frase por el silencio del usuario.
        with sd.RawInputStream(
            samplerate=16000,
            blocksize=8000,
            dtype="int16",
            channels=1,
            callback=callback_audio,
        ):
            print("🎤 Escuchando...")
            while texto_reconocido is None:
                datos = q.get()
                # AcceptWaveform retorna True al detectar silencio prolongado
                if reconocedor.AcceptWaveform(datos):
                    resultado = json.loads(reconocedor.Result())
                    texto_reconocido = resultado.get("text", "").strip()

        # ── FASE 2: Micrófono CERRADO — procesa y responde ───────────────────
        # Aquí el driver de audio está libre para reproducir la voz.

        # Ignora resultados vacíos (silencio puro o ruido ambiental)
        if not texto_reconocido:
            continue

        print(f"👤 Usuario: {texto_reconocido}")

        # Detecta si el usuario quiere cerrar el programa
        if any(normalizar(c) in normalizar(texto_reconocido) for c in comandos_salida):
            hablar(
                "Hasta luego. Recuerda siempre separar bien tus residuos. "
                "Juntos cuidamos el planeta."
            )
            print("\n✅ Programa cerrado correctamente.")
            break

        # Clasifica el residuo y responde en voz alta
        respuesta = clasificar(texto_reconocido)
        hablar(respuesta)


# =============================================================================
#  SECCIÓN 10: PUNTO DE ENTRADA
# =============================================================================

if __name__ == "__main__":
    try:
        escuchar()
    except KeyboardInterrupt:
        print("\n\n⛔ Programa detenido con Ctrl+C.")
    except Exception as error:
        print(f"\n❌ Error: {error}")
        print(
            "   Verifica que:\n"
            "   1. La carpeta 'model' contiene am/ conf/ graph/ ivector/\n"
            "   2. El micrófono está conectado y tiene permisos.\n"
            "   3. Las librerías vosk, sounddevice y pyttsx3 están instaladas."
        )
