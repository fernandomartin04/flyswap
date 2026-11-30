# ✈️ FlySwap - Plataforma de Cesión y Reventa de Reservas de Viaje

Proyecto grupal para la asignatura **Ampliación de Bases de Datos** (3º de Grado en Ingeniería del Software, Universidad Loyola Andalucía).

**Integrantes del grupo:**
* Fernando Martín González
* Alfonso Nicolás Martínez Márquez
* José María Tomillo Morera

---

## 🎯 Objetivo del Proyecto

Desarrollar una plataforma web que permita conectar usuarios que tienen una reserva de vuelo que no van a utilizar con compradores interesados en adquirirla, integrando de forma justificada cuatro tecnologías de bases de datos coordinadas por Django y orquestadas con Docker Compose.

---

## 🚀 Arquitectura Políglota (4 Bases de Datos)

| Base de Datos | Rol en FlySwap | Archivo principal |
| :--- | :--- | :--- |
| **SQLite (SQL)** | Fuente de verdad transaccional: usuarios, vuelos, reservas y operaciones (`transaction.atomic` + `select_for_update`). | [`reservas/models.py`](reservas/models.py) · [`reservas/views.py`](reservas/views.py) |
| **Redis (Clave-Valor)** | Caché de búsquedas frecuentes con TTL (`120 s`) e invalidación, bloqueo temporal de reserva en compra (`SET NX EX 180`) y código OTP de 6 dígitos. | [`reservas/redis_service.py`](reservas/redis_service.py) |
| **MongoDB (Documental)** | Registro sin esquema fijo de logs de actividad (`flyswap_logs.eventos`) y panel `/estadisticas/` calculado con pipelines `aggregate()`. | [`reservas/mongo_service.py`](reservas/mongo_service.py) |
| **Neo4j (Grafo)** | Grafo de afinidad `(Usuario)-[:INTERESADO_EN / :COMPRO / :PUBLICO]->(Reserva / Ciudad)` y recomendaciones personalizadas con consultas Cypher. | [`reservas/neo4j_service.py`](reservas/neo4j_service.py) |

---

## 🛠️ Puesta en Marcha Rápida

### 1. Configurar variables de entorno
```bash
cp .env.example .env
```

### 2. Construir y levantar los 4 contenedores
```bash
docker compose up --build -d
```

### 3. Poblar las 4 bases de datos con datos de prueba
```bash
docker exec -it flyswap_web python manage.py poblar_datos
```

### 4. Accesos y usuarios de prueba
* **Aplicación Web:** http://localhost:8000
* **Panel de Estadísticas (MongoDB):** http://localhost:8000/estadisticas/
* **Neo4j Browser:** http://localhost:7474
* **Usuarios listos:** `fernando`, `alfonso`, `josemaria` y `admin` (contraseña para todos: `1234`)

---

## 🧪 Guía Rápida de Demostración

1. **Caché en Redis:** Realiza una búsqueda en `/` dos veces seguidas; la primera vez consulta **SQL** y guarda en caché (`120 s`), y la segunda vez se sirve directamente desde **Redis**. Al publicar o comprar una reserva, la caché se invalida automáticamente.
2. **Bloqueo con TTL y OTP en Redis:** Entra con `josemaria` en una reserva disponible y pulsa **Iniciar compra**. Queda bloqueada `180 s` en Redis (si otro usuario entra verá la cuenta atrás del bloqueo) y se genera un código OTP de 6 dígitos para confirmar la compra en SQL.
3. **Analítica Documental en MongoDB:** Abre `/estadisticas/` para consultar en tiempo real los destinos más buscados, reservas más vistas, conteo por tipo de evento y últimos documentos insertados en `flyswap_logs.eventos`.
4. **Recomendaciones por Grafo en Neo4j:** Inicia sesión con `alfonso` o `fernando` y revisa al final de la página principal las reservas sugeridas mediante Cypher (interés directo y filtrado colaborativo).
