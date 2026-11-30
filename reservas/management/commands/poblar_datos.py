from datetime import timedelta
from decimal import Decimal
from django.core.management.base import BaseCommand
from django.contrib.auth.models import User
from django.utils import timezone
from reservas.models import Vuelo, Reserva, Operacion
from reservas import redis_service, mongo_service, neo4j_service


class Command(BaseCommand):
    help = "Carga datos de prueba coherentes en las 4 bases de datos (SQLite, Redis, MongoDB y Neo4j)"

    def handle(self, *args, **kwargs):
        self.stdout.write("==========================================================")
        self.stdout.write("CARGANDO DATOS DE PRUEBA EN FLYSWAP (4 BASES DE DATOS)")
        self.stdout.write("==========================================================")

        # 1. Limpiamos datos anteriores en orden (primero Operacion por la restricción PROTECT)
        Operacion.objects.all().delete()
        Reserva.objects.all().delete()
        Vuelo.objects.all().delete()

        # 2. Creamos los usuarios del grupo y un administrador (contraseña para todos: 1234)
        usuarios_datos = [
            ("admin", "admin@flyswap.es", True),
            ("fernando", "fernando@flyswap.es", False),
            ("alfonso", "alfonso@flyswap.es", False),
            ("josemaria", "josemaria@flyswap.es", False),
        ]

        usuarios = {}
        for username, email, es_admin in usuarios_datos:
            user, _ = User.objects.get_or_create(
                username=username,
                defaults={"email": email, "is_staff": es_admin, "is_superuser": es_admin}
            )
            user.set_password("1234")
            user.is_staff = es_admin
            user.is_superuser = es_admin
            user.save()
            usuarios[username] = user

        self.stdout.write("-> Usuarios listos: admin, fernando, alfonso, josemaria (password: 1234)")

        # 3. Calculamos fechas futuras relativas al día actual para que los vuelos nunca caduquen
        base = timezone.localtime().replace(second=0, microsecond=0)
        lista_vuelos = [
            ("FR4012", "Ryanair", "Sevilla", "Roma", 10, 9, 30, "150.00", "35.00"),
            ("IB3120", "Iberia", "Sevilla", "Madrid", 12, 8, 15, "110.00", "20.00"),
            ("VY2210", "Vueling", "Sevilla", "Barcelona", 14, 16, 45, "130.00", "25.00"),
            ("VY8140", "Vueling", "Madrid", "París", 16, 11, 0, "180.00", "30.00"),
            ("FR9910", "Ryanair", "Sevilla", "Londres", 19, 19, 20, "165.00", "40.00"),
            ("IB5090", "Iberia", "Madrid", "Roma", 22, 14, 10, "195.00", "25.00"),
        ]

        vuelos_obj = {}
        for cod, aero, orig, dest, dias_extra, hora, mins, p_orig, p_cambio in lista_vuelos:
            fecha = (base + timedelta(days=dias_extra)).replace(hour=hora, minute=mins)
            v = Vuelo.objects.create(
                codigo_vuelo=cod,
                aerolinea=aero,
                origen=orig,
                destino=dest,
                fecha_salida=fecha,
                precio_original=Decimal(p_orig),
                precio_cambio_nombre=Decimal(p_cambio),
            )
            vuelos_obj[cod] = v

        self.stdout.write(f"-> Vuelos futuros creados: {len(vuelos_obj)}")

        # 4. Creamos reservas publicadas por distintos usuarios (5 disponibles y 2 ya vendidas)
        lista_reservas = [
            ("LOC-101A", "fernando", "FR4012", "14A", "65.00", "DISPONIBLE"),
            ("LOC-102B", "alfonso", "IB3120", "08C", "50.00", "DISPONIBLE"),
            ("LOC-103C", "josemaria", "VY2210", "21F", "60.00", "DISPONIBLE"),
            ("LOC-104D", "fernando", "VY8140", "11B", "90.00", "DISPONIBLE"),
            ("LOC-105E", "alfonso", "FR9910", "04A", "70.00", "DISPONIBLE"),
            ("LOC-201X", "fernando", "IB5090", "16D", "100.00", "VENDIDA"),
            ("LOC-202Y", "josemaria", "FR4012", "15B", "70.00", "VENDIDA"),
        ]

        reservas_obj = {}
        for loc, vend_name, cod_vuelo, asiento, p_cesion, estado in lista_reservas:
            r = Reserva.objects.create(
                localizador=loc,
                vendedor=usuarios[vend_name],
                vuelo=vuelos_obj[cod_vuelo],
                asiento=asiento,
                precio_cesion=Decimal(p_cesion),
                estado=estado,
            )
            reservas_obj[loc] = r

        self.stdout.write(f"-> Reservas creadas: {len(reservas_obj)} (5 disponibles y 2 vendidas)")

        # 5. Creamos las operaciones cerradas para las 2 reservas vendidas
        r1 = reservas_obj["LOC-201X"]
        op1 = Operacion.objects.create(
            reserva=r1,
            vendedor=r1.vendedor,
            comprador=usuarios["josemaria"],
            importe_pagado=r1.precio_total_comprador,
        )

        r2 = reservas_obj["LOC-202Y"]
        op2 = Operacion.objects.create(
            reserva=r2,
            vendedor=r2.vendedor,
            comprador=usuarios["alfonso"],
            importe_pagado=r2.precio_total_comprador,
        )

        self.stdout.write("-> Operaciones históricas creadas: 2")
        self.stdout.write(self.style.SUCCESS("-> SQLite: datos principales cargados con éxito"))

        # 6. Vaciamos la caché de búsquedas en Redis
        borradas = redis_service.invalidar_cache_busquedas()
        self.stdout.write(f"-> Redis: caché de búsquedas limpiada ({borradas} claves eliminadas)")

        # 7. Cargamos actividad inicial en MongoDB para el panel de estadísticas
        total_eventos = mongo_service.poblar_eventos_iniciales(reservas_obj)
        if total_eventos is not None:
            self.stdout.write(self.style.SUCCESS(f"-> MongoDB: {total_eventos} eventos iniciales cargados en flyswap_logs.eventos"))
        else:
            self.stdout.write(self.style.WARNING("-> MongoDB: no disponible"))

        # 8. Cargamos los nodos y relaciones iniciales en Neo4j para las recomendaciones
        resumen_grafo = neo4j_service.poblar_grafo_inicial(reservas_obj, [op1, op2])
        if resumen_grafo is not None:
            nodos, relaciones = resumen_grafo
            self.stdout.write(self.style.SUCCESS(f"-> Neo4j: grafo inicial creado ({nodos} nodos y {relaciones} relaciones)"))
        else:
            self.stdout.write(self.style.WARNING("-> Neo4j: no disponible"))
