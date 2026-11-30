from django.conf import settings
from neo4j import GraphDatabase
from neo4j.exceptions import Neo4jError, ServiceUnavailable

# =========================================================================
# CONFIGURACIÓN Y CONEXIÓN A NEO4J
# Modelamos un grafo con nodos Usuario, Reserva y Ciudad para recomendar
# reservas mediante consultas Cypher basadas en intereses compartidos
# =========================================================================
driver = GraphDatabase.driver(
    settings.NEO4J_URI,
    auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
    connection_timeout=2.0,
)


# =========================================================================
# 1. SINCRONIZACIÓN DE ACCIONES EN EL GRAFO (CYPHER)
# =========================================================================
def registrar_interes_ciudad(username, ciudad):
    # Normalizamos el nombre (ej. "roma" -> "Roma") para no duplicar nodos Ciudad
    ciudad_limpia = (ciudad or '').strip().title()
    if not username or not ciudad_limpia:
        return False

    consulta = """
    MERGE (u:Usuario {username: $username})
    MERGE (c:Ciudad {nombre: $ciudad})
    MERGE (u)-[:INTERESADO_EN]->(c)
    """
    try:
        with driver.session() as sesion:
            sesion.run(consulta, username=username, ciudad=ciudad_limpia)
        return True
    except (Neo4jError, ServiceUnavailable, OSError):
        return False


def registrar_publicacion_grafo(username, reserva):
    if not username or not reserva:
        return False

    consulta = """
    MERGE (u:Usuario {username: $username})
    MERGE (c:Ciudad {nombre: $destino})
    MERGE (r:Reserva {id_sql: $id_sql})
    SET r.localizador = $localizador,
        r.precio_total = $precio_total,
        r.estado = $estado
    MERGE (u)-[:PUBLICO]->(r)
    MERGE (r)-[:VA_HACIA]->(c)
    """
    try:
        with driver.session() as sesion:
            sesion.run(
                consulta,
                username=username,
                destino=reserva.vuelo.destino.strip().title(),
                id_sql=reserva.id,
                localizador=reserva.localizador,
                precio_total=float(reserva.precio_total_comprador),
                estado=reserva.estado,
            )
        return True
    except (Neo4jError, ServiceUnavailable, OSError):
        return False


def registrar_compra_grafo(username, reserva):
    if not username or not reserva:
        return False

    consulta = """
    MERGE (u:Usuario {username: $username})
    MERGE (c:Ciudad {nombre: $destino})
    MERGE (r:Reserva {id_sql: $id_sql})
    SET r.localizador = $localizador,
        r.precio_total = $precio_total,
        r.estado = 'VENDIDA'
    MERGE (u)-[:COMPRO]->(r)
    MERGE (r)-[:VA_HACIA]->(c)
    MERGE (u)-[:INTERESADO_EN]->(c)
    """
    try:
        with driver.session() as sesion:
            sesion.run(
                consulta,
                username=username,
                destino=reserva.vuelo.destino.strip().title(),
                id_sql=reserva.id,
                localizador=reserva.localizador,
                precio_total=float(reserva.precio_total_comprador),
            )
        return True
    except (Neo4jError, ServiceUnavailable, OSError):
        return False


# =========================================================================
# 2. MOTOR DE RECOMENDACIONES CON CYPHER
# =========================================================================
def obtener_recomendaciones(username, limite=4):
    if not username:
        return True, []

    recomendaciones = []
    ids_vistos = set()

    # Paso 1: Reservas disponibles hacia ciudades donde el usuario mostró interés directo
    cypher_directo = """
    MATCH (u:Usuario {username: $username})-[:INTERESADO_EN]->(c:Ciudad)<-[:VA_HACIA]-(r:Reserva)
    WHERE r.estado = 'DISPONIBLE'
      AND NOT (u)-[:PUBLICO]->(r)
      AND NOT (u)-[:COMPRO]->(r)
    RETURN DISTINCT r.id_sql AS id_sql, c.nombre AS ciudad, r.precio_total AS precio_total
    ORDER BY precio_total ASC
    LIMIT $limite
    """

    # Paso 2: Filtrado colaborativo (destinos que interesan a otros usuarios con gustos comunes)
    cypher_colaborativo = """
    MATCH (u:Usuario {username: $username})-[:INTERESADO_EN]->(c_comun:Ciudad)<-[:INTERESADO_EN]-(otro:Usuario)-[:INTERESADO_EN]->(c_nueva:Ciudad)<-[:VA_HACIA]-(r:Reserva)
    WHERE otro <> u
      AND r.estado = 'DISPONIBLE'
      AND NOT (u)-[:PUBLICO]->(r)
      AND NOT (u)-[:COMPRO]->(r)
      AND NOT (u)-[:INTERESADO_EN]->(c_nueva)
    RETURN DISTINCT r.id_sql AS id_sql, c_nueva.nombre AS ciudad, c_comun.nombre AS ciudad_comun, r.precio_total AS precio_total
    ORDER BY precio_total ASC
    LIMIT $limite
    """

    try:
        with driver.session() as sesion:
            for reg in sesion.run(cypher_directo, username=username, limite=limite):
                id_sql = reg['id_sql']
                if id_sql not in ids_vistos:
                    ids_vistos.add(id_sql)
                    recomendaciones.append({
                        'id_sql': id_sql,
                        'motivo': f"Porque mostraste interés en {reg['ciudad']}",
                    })

            restantes = limite - len(recomendaciones)
            if restantes > 0:
                for reg in sesion.run(cypher_colaborativo, username=username, limite=restantes):
                    id_sql = reg['id_sql']
                    if id_sql not in ids_vistos:
                        ids_vistos.add(id_sql)
                        recomendaciones.append({
                            'id_sql': id_sql,
                            'motivo': f"Afín a tu interés en {reg['ciudad_comun']} (recomendado por otros usuarios)",
                        })

        return True, recomendaciones
    except (Neo4jError, ServiceUnavailable, OSError):
        return False, []


# =========================================================================
# 3. CARGA INICIAL DEL GRAFO DE PRUEBA (usada en poblar_datos)
# =========================================================================
def poblar_grafo_inicial(reservas_obj, operaciones):
    try:
        with driver.session() as sesion:
            sesion.run("MATCH (n) DETACH DELETE n")

        for r in reservas_obj.values():
            registrar_publicacion_grafo(r.vendedor.username, r)

        for op in operaciones:
            registrar_compra_grafo(op.comprador.username, op.reserva)

        intereses_iniciales = [
            ('alfonso', 'París'),
            ('josemaria', 'Londres'),
            ('fernando', 'Londres'),
            ('fernando', 'Barcelona'),
        ]
        for username, ciudad in intereses_iniciales:
            registrar_interes_ciudad(username, ciudad)

        with driver.session() as sesion:
            total_nodos = sesion.run("MATCH (n) RETURN count(n) AS total").single()['total']
            total_relaciones = sesion.run("MATCH ()-[r]->() RETURN count(r) AS total").single()['total']
        return total_nodos, total_relaciones
    except (Neo4jError, ServiceUnavailable, OSError):
        return None
