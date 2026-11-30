import json
import random
import redis
from django.conf import settings

# =========================================================================
# CONFIGURACIÓN Y CONEXIÓN A REDIS
# Guardamos en memoria datos temporales con caducidad automática (TTL):
# caché de búsquedas, bloqueo temporal de compra y códigos OTP
# =========================================================================
TTL_CACHE_BUSQUEDA = 120   # 2 minutos para la caché del buscador
TTL_LOCK_COMPRA = 180      # 3 minutos de bloqueo mientras el comprador confirma
TTL_OTP = 180              # 3 minutos de validez para el código OTP
MAX_INTENTOS_OTP = 5       # Máximo de fallos permitidos al introducir el OTP

# Timeouts cortos (1 s) para que la web no se quede colgada si Redis está apagado
cliente = redis.Redis(
    host=settings.REDIS_HOST,
    port=settings.REDIS_PORT,
    decode_responses=True,
    socket_connect_timeout=1,
    socket_timeout=1,
)


# =========================================================================
# 1. CACHÉ DE BÚSQUEDAS FRECUENTES CON TTL E INVALIDACIÓN
# =========================================================================
def _clave_busqueda(origen, destino):
    # Pasamos a minúsculas sin espacios extra para reutilizar la misma clave
    return f"cache:busqueda:{origen.strip().lower()}:{destino.strip().lower()}"


def obtener_busqueda_cache(origen, destino):
    try:
        datos_json = cliente.get(_clave_busqueda(origen, destino))
        if datos_json is None:
            return None
        return json.loads(datos_json)
    except redis.exceptions.RedisError:
        return None


def guardar_busqueda_cache(origen, destino, resultados):
    try:
        cliente.set(
            _clave_busqueda(origen, destino),
            json.dumps(resultados),
            ex=TTL_CACHE_BUSQUEDA,
        )
        return True
    except redis.exceptions.RedisError:
        return False


def invalidar_cache_busquedas():
    # Se llama al publicar o comprar una reserva para borrar los listados antiguos
    try:
        claves = list(cliente.scan_iter(match="cache:busqueda:*", count=100))
        if claves:
            cliente.delete(*claves)
        return len(claves)
    except redis.exceptions.RedisError:
        return 0


# =========================================================================
# 2. BLOQUEO TEMPORAL DE RESERVA DURANTE LA COMPRA (SET NX EX)
# =========================================================================
def _clave_lock(reserva_id):
    return f"lock:reserva:{reserva_id}"


def adquirir_lock(reserva_id, user_id):
    # SET con NX y EX crea la clave de forma atómica solo si no existe todavía.
    # Devuelve (conseguido, segundos_restantes) o None si Redis no está disponible
    clave = _clave_lock(reserva_id)
    try:
        conseguido = cliente.set(clave, str(user_id), nx=True, ex=TTL_LOCK_COMPRA)
        if conseguido:
            return True, TTL_LOCK_COMPRA

        propietario = cliente.get(clave)
        if propietario == str(user_id):
            cliente.expire(clave, TTL_LOCK_COMPRA)
            return True, TTL_LOCK_COMPRA

        return False, max(cliente.ttl(clave), 0)
    except redis.exceptions.RedisError:
        return None


def estado_lock(reserva_id, user_id):
    # Comprueba quién tiene el bloqueo actual para mostrarlo en la ficha de detalle.
    # Devuelve (es_mio, segundos_restantes) o None si Redis no responde
    clave = _clave_lock(reserva_id)
    try:
        propietario = cliente.get(clave)
        if propietario is None:
            return False, 0
        return propietario == str(user_id), max(cliente.ttl(clave), 0)
    except redis.exceptions.RedisError:
        return None


def liberar_lock(reserva_id, user_id):
    # Liberamos el bloqueo únicamente si sigue perteneciendo a este usuario
    clave = _clave_lock(reserva_id)
    try:
        if cliente.get(clave) == str(user_id):
            cliente.delete(clave)
    except redis.exceptions.RedisError:
        pass


# =========================================================================
# 3. CÓDIGO OTP TEMPORAL DE 6 DÍGITOS PARA CONFIRMAR LA COMPRA
# =========================================================================
def _clave_otp(reserva_id, user_id):
    return f"otp:compra:{reserva_id}:{user_id}"


def _clave_intentos(reserva_id, user_id):
    return f"otp:intentos:{reserva_id}:{user_id}"


def generar_otp(reserva_id, user_id):
    # Generamos un código aleatorio de 6 cifras y lo guardamos en Redis con TTL
    codigo = str(random.randint(100000, 999999))
    try:
        cliente.set(_clave_otp(reserva_id, user_id), codigo, ex=TTL_OTP)
        cliente.delete(_clave_intentos(reserva_id, user_id))
        return codigo
    except redis.exceptions.RedisError:
        return None


def validar_otp(reserva_id, user_id, codigo_introducido):
    # Devuelve (estado, intentos_restantes) o None si Redis falla
    try:
        codigo_guardado = cliente.get(_clave_otp(reserva_id, user_id))
        if codigo_guardado is None:
            return 'CADUCADO', 0

        if codigo_guardado == codigo_introducido.strip():
            return 'OK', MAX_INTENTOS_OTP

        # Si falla el código, incrementamos el contador de intentos en Redis
        clave_intentos = _clave_intentos(reserva_id, user_id)
        fallos = cliente.incr(clave_intentos)
        cliente.expire(clave_intentos, TTL_OTP)

        if fallos >= MAX_INTENTOS_OTP:
            return 'AGOTADO', 0
        return 'INCORRECTO', MAX_INTENTOS_OTP - fallos
    except redis.exceptions.RedisError:
        return None


def limpiar_proceso_compra(reserva_id, user_id):
    # Limpia el OTP, los intentos y el bloqueo al completar o cancelar la compra
    try:
        cliente.delete(_clave_otp(reserva_id, user_id), _clave_intentos(reserva_id, user_id))
    except redis.exceptions.RedisError:
        pass
    liberar_lock(reserva_id, user_id)
