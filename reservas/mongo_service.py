from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from pymongo import MongoClient
from pymongo.errors import PyMongoError

# =========================================================================
# CONFIGURACIÓN Y CONEXIÓN A MONGODB
# Usamos una colección documental ('eventos') sin esquema fijo porque cada
# acción guarda campos distintos, y calculamos métricas con aggregate()
# =========================================================================
cliente = MongoClient(
    host=settings.MONGO_HOST,
    port=settings.MONGO_PORT,
    serverSelectionTimeoutMS=2000,
    connectTimeoutMS=2000,
    socketTimeoutMS=2000,
)

bd = cliente[settings.MONGO_DB]
coleccion_eventos = bd['eventos']

ETIQUETAS_EVENTO = {
    'busqueda': 'Búsqueda de vuelos',
    'ver_detalle': 'Visita a detalle de reserva',
    'publicar_reserva': 'Publicación de reserva',
    'compra_completada': 'Compra completada',
    'inicio_sesion': 'Inicio de sesión',
}


def _nombre_usuario(usuario):
    if usuario and getattr(usuario, 'is_authenticated', False):
        return usuario.username
    return 'anonimo'


def _insertar_evento(documento):
    # Si MongoDB estuviera apagado, capturamos el error para no cortar la navegación
    try:
        coleccion_eventos.insert_one(documento)
        return True
    except PyMongoError:
        return False


# =========================================================================
# 1. REGISTRO DE EVENTOS DE ACTIVIDAD (DOCUMENTOS JSON FLEXIBLES)
# =========================================================================
def registrar_busqueda(usuario, origen_buscado, destino_buscado, num_resultados):
    return _insertar_evento({
        'tipo': 'busqueda',
        'usuario': _nombre_usuario(usuario),
        'origen_buscado': origen_buscado.strip(),
        'destino_buscado': destino_buscado.strip(),
        'num_resultados': int(num_resultados),
        'fecha': timezone.now(),
    })


def registrar_ver_detalle(usuario, reserva):
    return _insertar_evento({
        'tipo': 'ver_detalle',
        'usuario': _nombre_usuario(usuario),
        'reserva_id': reserva.id,
        'localizador': reserva.localizador,
        'origen': reserva.vuelo.origen,
        'destino': reserva.vuelo.destino,
        'precio_total': float(reserva.precio_total_comprador),
        'fecha': timezone.now(),
    })


def registrar_publicacion(usuario, reserva):
    return _insertar_evento({
        'tipo': 'publicar_reserva',
        'usuario': _nombre_usuario(usuario),
        'localizador': reserva.localizador,
        'origen': reserva.vuelo.origen,
        'destino': reserva.vuelo.destino,
        'precio_cesion': float(reserva.precio_cesion),
        'fecha': timezone.now(),
    })


def registrar_compra(comprador, vendedor, reserva):
    return _insertar_evento({
        'tipo': 'compra_completada',
        'usuario': _nombre_usuario(comprador),
        'comprador': _nombre_usuario(comprador),
        'vendedor': vendedor.username if vendedor else 'desconocido',
        'localizador': reserva.localizador,
        'destino': reserva.vuelo.destino,
        'importe_pagado': float(reserva.precio_total_comprador),
        'fecha': timezone.now(),
    })


def registrar_login(usuario):
    return _insertar_evento({
        'tipo': 'inicio_sesion',
        'usuario': _nombre_usuario(usuario),
        'fecha': timezone.now(),
    })


# =========================================================================
# 2. CONSULTAS DE AGREGACIÓN (AGGREGATE) PARA EL PANEL /estadisticas/
# =========================================================================
def _resumir_evento(doc):
    tipo = doc.get('tipo', '')
    if tipo == 'busqueda':
        origen = doc.get('origen_buscado') or 'Cualquiera'
        destino = doc.get('destino_buscado') or 'Cualquiera'
        return f"Origen: {origen} -> Destino: {destino} ({doc.get('num_resultados', 0)} resultados)"
    if tipo == 'ver_detalle':
        return f"Reserva {doc.get('localizador', '-')} hacia {doc.get('destino', '-')} ({doc.get('precio_total', 0):.2f} €)"
    if tipo == 'publicar_reserva':
        return f"Publicó {doc.get('localizador', '-')} ({doc.get('origen', '-')} -> {doc.get('destino', '-')}) por {doc.get('precio_cesion', 0):.2f} €"
    if tipo == 'compra_completada':
        return f"Compró {doc.get('localizador', '-')} a {doc.get('vendedor', '-')} (destino {doc.get('destino', '-')}, {doc.get('importe_pagado', 0):.2f} €)"
    if tipo == 'inicio_sesion':
        return "Acceso correcto a la plataforma"
    return str(doc)


def obtener_estadisticas():
    try:
        total_eventos = coleccion_eventos.count_documents({})

        # Top 5 destinos más buscados
        pipeline_destinos_buscados = [
            {'$match': {'tipo': 'busqueda', 'destino_buscado': {'$ne': ''}}},
            {'$group': {'_id': '$destino_buscado', 'total': {'$sum': 1}}},
            {'$sort': {'total': -1, '_id': 1}},
            {'$limit': 5},
        ]
        top_destinos_buscados = [
            {'destino': item['_id'], 'total': item['total']}
            for item in coleccion_eventos.aggregate(pipeline_destinos_buscados)
        ]

        # Top 5 destinos con más visitas a sus fichas de detalle
        pipeline_destinos_vistos = [
            {'$match': {'tipo': 'ver_detalle', 'destino': {'$exists': True, '$ne': ''}}},
            {'$group': {'_id': '$destino', 'total': {'$sum': 1}}},
            {'$sort': {'total': -1, '_id': 1}},
            {'$limit': 5},
        ]
        top_destinos_vistos = [
            {'destino': item['_id'], 'total': item['total']}
            for item in coleccion_eventos.aggregate(pipeline_destinos_vistos)
        ]

        # Conteo de eventos agrupados por tipo de acción
        pipeline_por_tipo = [
            {'$group': {'_id': '$tipo', 'total': {'$sum': 1}}},
            {'$sort': {'total': -1}},
        ]
        eventos_por_tipo = [
            {
                'tipo': item['_id'],
                'etiqueta': ETIQUETAS_EVENTO.get(item['_id'], item['_id']),
                'total': item['total'],
            }
            for item in coleccion_eventos.aggregate(pipeline_por_tipo)
        ]

        # Últimos 15 eventos registrados en tiempo real
        ultimos_eventos = []
        for doc in coleccion_eventos.find().sort('fecha', -1).limit(15):
            tipo = doc.get('tipo', 'desconocido')
            ultimos_eventos.append({
                'tipo': tipo,
                'etiqueta': ETIQUETAS_EVENTO.get(tipo, tipo),
                'usuario': doc.get('usuario') or doc.get('comprador') or 'anonimo',
                'resumen': _resumir_evento(doc),
                'fecha': doc.get('fecha'),
            })

        return {
            'disponible': True,
            'total_eventos': total_eventos,
            'top_destinos_buscados': top_destinos_buscados,
            'top_destinos_vistos': top_destinos_vistos,
            'eventos_por_tipo': eventos_por_tipo,
            'ultimos_eventos': ultimos_eventos,
        }
    except PyMongoError:
        return {
            'disponible': False,
            'total_eventos': 0,
            'top_destinos_buscados': [],
            'top_destinos_vistos': [],
            'eventos_por_tipo': [],
            'ultimos_eventos': [],
        }


# =========================================================================
# 3. CARGA INICIAL DE EVENTOS DE PRUEBA (usada en poblar_datos)
# =========================================================================
def poblar_eventos_iniciales(reservas_obj):
    try:
        coleccion_eventos.delete_many({})

        ahora = timezone.now()
        r_roma = reservas_obj.get('LOC-101A')
        r_madrid = reservas_obj.get('LOC-102B')
        r_bcn = reservas_obj.get('LOC-103C')
        r_paris = reservas_obj.get('LOC-104D')
        r_londres = reservas_obj.get('LOC-105E')
        r_vendida1 = reservas_obj.get('LOC-201X')
        r_vendida2 = reservas_obj.get('LOC-202Y')

        eventos_iniciales = [
            {'tipo': 'inicio_sesion', 'usuario': 'fernando', 'fecha': ahora - timedelta(hours=12)},
            {'tipo': 'inicio_sesion', 'usuario': 'alfonso', 'fecha': ahora - timedelta(hours=10)},
            {'tipo': 'inicio_sesion', 'usuario': 'josemaria', 'fecha': ahora - timedelta(hours=8)},
            {'tipo': 'busqueda', 'usuario': 'josemaria', 'origen_buscado': 'Sevilla', 'destino_buscado': 'Roma', 'num_resultados': 1, 'fecha': ahora - timedelta(hours=7, minutes=40)},
            {'tipo': 'busqueda', 'usuario': 'alfonso', 'origen_buscado': 'Sevilla', 'destino_buscado': 'Roma', 'num_resultados': 1, 'fecha': ahora - timedelta(hours=7, minutes=10)},
            {'tipo': 'busqueda', 'usuario': 'anonimo', 'origen_buscado': '', 'destino_buscado': 'Roma', 'num_resultados': 1, 'fecha': ahora - timedelta(hours=6, minutes=30)},
            {'tipo': 'busqueda', 'usuario': 'alfonso', 'origen_buscado': 'Madrid', 'destino_buscado': 'París', 'num_resultados': 1, 'fecha': ahora - timedelta(hours=5, minutes=50)},
            {'tipo': 'busqueda', 'usuario': 'josemaria', 'origen_buscado': '', 'destino_buscado': 'París', 'num_resultados': 1, 'fecha': ahora - timedelta(hours=5, minutes=15)},
            {'tipo': 'busqueda', 'usuario': 'fernando', 'origen_buscado': 'Sevilla', 'destino_buscado': 'Londres', 'num_resultados': 1, 'fecha': ahora - timedelta(hours=4, minutes=45)},
            {'tipo': 'busqueda', 'usuario': 'anonimo', 'origen_buscado': 'Sevilla', 'destino_buscado': 'Barcelona', 'num_resultados': 1, 'fecha': ahora - timedelta(hours=4)},
        ]

        if r_roma:
            eventos_iniciales.extend([
                {'tipo': 'ver_detalle', 'usuario': 'alfonso', 'reserva_id': r_roma.id, 'localizador': r_roma.localizador, 'origen': r_roma.vuelo.origen, 'destino': r_roma.vuelo.destino, 'precio_total': float(r_roma.precio_total_comprador), 'fecha': ahora - timedelta(hours=3, minutes=50)},
                {'tipo': 'ver_detalle', 'usuario': 'josemaria', 'reserva_id': r_roma.id, 'localizador': r_roma.localizador, 'origen': r_roma.vuelo.origen, 'destino': r_roma.vuelo.destino, 'precio_total': float(r_roma.precio_total_comprador), 'fecha': ahora - timedelta(hours=3, minutes=20)},
            ])
        if r_paris:
            eventos_iniciales.append(
                {'tipo': 'ver_detalle', 'usuario': 'alfonso', 'reserva_id': r_paris.id, 'localizador': r_paris.localizador, 'origen': r_paris.vuelo.origen, 'destino': r_paris.vuelo.destino, 'precio_total': float(r_paris.precio_total_comprador), 'fecha': ahora - timedelta(hours=2, minutes=50)}
            )
        if r_londres:
            eventos_iniciales.append(
                {'tipo': 'ver_detalle', 'usuario': 'fernando', 'reserva_id': r_londres.id, 'localizador': r_londres.localizador, 'origen': r_londres.vuelo.origen, 'destino': r_londres.vuelo.destino, 'precio_total': float(r_londres.precio_total_comprador), 'fecha': ahora - timedelta(hours=2, minutes=15)}
            )
        if r_bcn:
            eventos_iniciales.append(
                {'tipo': 'ver_detalle', 'usuario': 'fernando', 'reserva_id': r_bcn.id, 'localizador': r_bcn.localizador, 'origen': r_bcn.vuelo.origen, 'destino': r_bcn.vuelo.destino, 'precio_total': float(r_bcn.precio_total_comprador), 'fecha': ahora - timedelta(hours=1, minutes=45)}
            )

        for idx, r in enumerate([r_roma, r_madrid, r_bcn, r_paris, r_londres]):
            if r:
                eventos_iniciales.append({
                    'tipo': 'publicar_reserva',
                    'usuario': r.vendedor.username,
                    'localizador': r.localizador,
                    'origen': r.vuelo.origen,
                    'destino': r.vuelo.destino,
                    'precio_cesion': float(r.precio_cesion),
                    'fecha': ahora - timedelta(hours=9 - idx),
                })

        if r_vendida1:
            eventos_iniciales.append({
                'tipo': 'compra_completada',
                'usuario': 'josemaria',
                'comprador': 'josemaria',
                'vendedor': r_vendida1.vendedor.username,
                'localizador': r_vendida1.localizador,
                'destino': r_vendida1.vuelo.destino,
                'importe_pagado': float(r_vendida1.precio_total_comprador),
                'fecha': ahora - timedelta(hours=1, minutes=10),
            })
        if r_vendida2:
            eventos_iniciales.append({
                'tipo': 'compra_completada',
                'usuario': 'alfonso',
                'comprador': 'alfonso',
                'vendedor': r_vendida2.vendedor.username,
                'localizador': r_vendida2.localizador,
                'destino': r_vendida2.vuelo.destino,
                'importe_pagado': float(r_vendida2.precio_total_comprador),
                'fecha': ahora - timedelta(minutes=35),
            })

        resultado = coleccion_eventos.insert_many(eventos_iniciales)
        return len(resultado.inserted_ids)
    except PyMongoError:
        return None
