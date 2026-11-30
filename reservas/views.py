from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from django.utils import timezone
from .models import Vuelo, Reserva, Operacion
from . import redis_service, mongo_service, neo4j_service


# =========================================================================
# FUNCIONES AUXILIARES SENCILLAS PARA LAS VISTAS
# =========================================================================
def _reserva_a_fila(r):
    # Convertimos la reserva a tipos básicos (texto y números) para guardarla directamente en JSON en Redis
    return {
        'id': r.id,
        'codigo_vuelo': r.vuelo.codigo_vuelo,
        'aerolinea': r.vuelo.aerolinea,
        'asiento': r.asiento,
        'origen': r.vuelo.origen,
        'destino': r.vuelo.destino,
        'fecha_salida': timezone.localtime(r.vuelo.fecha_salida).strftime('%d/%m/%Y %H:%M'),
        'vendedor': r.vendedor.username,
        'precio_original': float(r.vuelo.precio_original),
        'precio_cesion': float(r.precio_cesion),
        'precio_cambio_nombre': float(r.vuelo.precio_cambio_nombre),
        'precio_total': float(r.precio_total_comprador),
        'ahorro': float(r.ahorro_comprador),
    }


def _obtener_reservas_recomendadas(usuario):
    # Pedimos a Neo4j los IDs recomendados y comprobamos en SQL que sigan disponibles y sean vuelos futuros
    if not usuario.is_authenticated:
        return True, []

    neo4j_disponible, recs_grafo = neo4j_service.obtener_recomendaciones(usuario.username, limite=4)
    if not neo4j_disponible or not recs_grafo:
        return neo4j_disponible, []

    ids_sql = [item['id_sql'] for item in recs_grafo]
    motivos_por_id = {item['id_sql']: item['motivo'] for item in recs_grafo}

    reservas_sql = Reserva.objects.select_related('vuelo', 'vendedor').filter(
        id__in=ids_sql,
        estado='DISPONIBLE',
        vuelo__fecha_salida__gt=timezone.now(),
    ).exclude(vendedor=usuario)

    por_id = {r.id: r for r in reservas_sql}
    recomendadas = [
        {'reserva': por_id[rid], 'motivo': motivos_por_id[rid]}
        for rid in ids_sql if rid in por_id
    ]
    return True, recomendadas


def _motivo_no_comprable(reserva, usuario):
    if reserva.estado != 'DISPONIBLE':
        return 'Esta reserva ya no está disponible.'
    if reserva.vuelo.fecha_salida <= timezone.now():
        return 'No se puede comprar una reserva de un vuelo que ya ha salido.'
    if reserva.vendedor == usuario:
        return 'No puedes comprar una reserva que has publicado tú mismo.'
    return None


# =========================================================================
# F3: PÁGINA PRINCIPAL, BUSCADOR (CACHÉ REDIS) Y RECOMENDACIONES (NEO4J)
# =========================================================================
def inicio(request):
    origen_q = request.GET.get('origen', '').strip()
    destino_q = request.GET.get('destino', '').strip()

    # 1. Primero comprobamos si esta búsqueda ya está guardada en la caché de Redis
    reservas = redis_service.obtener_busqueda_cache(origen_q, destino_q)

    if reservas is not None:
        origen_datos = 'redis'
    else:
        # 2. Si no está en caché, consultamos SQL y guardamos el resultado en Redis con TTL
        consulta = Reserva.objects.select_related('vuelo', 'vendedor').filter(
            estado='DISPONIBLE',
            vuelo__fecha_salida__gt=timezone.now(),
        )
        if origen_q:
            consulta = consulta.filter(vuelo__origen__icontains=origen_q)
        if destino_q:
            consulta = consulta.filter(vuelo__destino__icontains=destino_q)

        reservas = [_reserva_a_fila(r) for r in consulta.order_by('vuelo__fecha_salida')]

        if redis_service.guardar_busqueda_cache(origen_q, destino_q, reservas):
            origen_datos = 'sql'
        else:
            origen_datos = 'sql_sin_redis'

    # 3. Si el usuario usó el buscador, guardamos el log en MongoDB y el interés real en Neo4j
    if origen_q or destino_q:
        mongo_service.registrar_busqueda(request.user, origen_q, destino_q, len(reservas))
        if request.user.is_authenticated and destino_q and reservas:
            # Guardamos el nombre real de la ciudad encontrada para no meter búsquedas incompletas al grafo
            for ciudad in {r['destino'] for r in reservas}:
                neo4j_service.registrar_interes_ciudad(request.user.username, ciudad)

    # 4. Consultamos las recomendaciones personalizadas en Neo4j
    neo4j_disponible, recomendaciones = _obtener_reservas_recomendadas(request.user)

    contexto = {
        'reservas': reservas,
        'origen_q': origen_q,
        'destino_q': destino_q,
        'origen_datos': origen_datos,
        'ttl_cache': redis_service.TTL_CACHE_BUSQUEDA,
        'neo4j_disponible': neo4j_disponible,
        'recomendaciones': recomendaciones,
    }
    return render(request, 'reservas/inicio.html', contexto)


# =========================================================================
# F4: DETALLE DE RESERVA Y ESTADO DEL BLOQUEO EN REDIS
# =========================================================================
def detalle_reserva(request, reserva_id):
    reserva = get_object_or_404(Reserva.objects.select_related('vuelo', 'vendedor'), id=reserva_id)

    lock_mio = False
    lock_segundos = 0
    redis_caido = False

    if reserva.estado == 'DISPONIBLE' and request.user.is_authenticated:
        info_lock = redis_service.estado_lock(reserva.id, request.user.id)
        if info_lock is None:
            redis_caido = True
        else:
            lock_mio, lock_segundos = info_lock

    # Solo registramos visita e interés si no es el propio vendedor ni viene de recargar su propio bloqueo
    if request.user != reserva.vendedor and not lock_mio:
        mongo_service.registrar_ver_detalle(request.user, reserva)
        if request.user.is_authenticated:
            neo4j_service.registrar_interes_ciudad(request.user.username, reserva.vuelo.destino)

    contexto = {
        'reserva': reserva,
        'lock_mio': lock_mio,
        'lock_ajeno_segundos': lock_segundos if (lock_segundos and not lock_mio) else 0,
        'lock_segundos': lock_segundos,
        'redis_caido': redis_caido,
    }
    return render(request, 'reservas/detalle.html', contexto)


# =========================================================================
# F5: PROCESO DE COMPRA CON BLOQUEO TEMPORAL + OTP (REDIS) Y CIERRE EN SQL
# =========================================================================
@login_required(login_url='login_usuario')
def iniciar_compra(request, reserva_id):
    if request.method != 'POST':
        return redirect('detalle_reserva', reserva_id=reserva_id)

    reserva = get_object_or_404(Reserva.objects.select_related('vuelo', 'vendedor'), id=reserva_id)

    motivo = _motivo_no_comprable(reserva, request.user)
    if motivo:
        messages.error(request, motivo)
        return redirect('detalle_reserva', reserva_id=reserva.id)

    res_lock = redis_service.adquirir_lock(reserva.id, request.user.id)
    if res_lock is None:
        messages.error(request, 'El servicio de verificación (Redis) no está disponible ahora mismo.')
        return redirect('detalle_reserva', reserva_id=reserva.id)

    conseguido, segundos = res_lock
    if not conseguido:
        messages.error(request, f'Otro usuario está comprando esta reserva. Inténtalo de nuevo en {segundos} segundos.')
        return redirect('detalle_reserva', reserva_id=reserva.id)

    codigo = redis_service.generar_otp(reserva.id, request.user.id)
    if codigo is None:
        redis_service.liberar_lock(reserva.id, request.user.id)
        messages.error(request, 'El servicio de verificación (Redis) no está disponible ahora mismo.')
        return redirect('detalle_reserva', reserva_id=reserva.id)

    # Mostramos el código OTP en pantalla simulando el envío por SMS o correo electrónico
    messages.info(
        request,
        f'Reserva bloqueada para ti durante {segundos // 60} minutos. Tu código OTP de confirmación es: {codigo}'
    )
    return redirect('detalle_reserva', reserva_id=reserva.id)


@login_required(login_url='login_usuario')
def cancelar_compra(request, reserva_id):
    if request.method == 'POST':
        redis_service.limpiar_proceso_compra(reserva_id, request.user.id)
        messages.info(request, 'Has cancelado la compra y la reserva vuelve a estar disponible.')
    return redirect('detalle_reserva', reserva_id=reserva_id)


@login_required(login_url='login_usuario')
def comprar_reserva(request, reserva_id):
    if request.method != 'POST':
        return redirect('detalle_reserva', reserva_id=reserva_id)

    codigo_introducido = request.POST.get('otp', '')

    # 1. Comprobamos en Redis que el bloqueo sigue activo para este usuario y que el OTP es válido
    info_lock = redis_service.estado_lock(reserva_id, request.user.id)
    if info_lock is None:
        messages.error(request, 'El servicio de verificación (Redis) no está disponible ahora mismo.')
        return redirect('detalle_reserva', reserva_id=reserva_id)

    lock_mio, _ = info_lock
    if not lock_mio:
        messages.error(request, 'Tu bloqueo de 3 minutos ha caducado o no has iniciado la compra.')
        return redirect('detalle_reserva', reserva_id=reserva_id)

    validacion = redis_service.validar_otp(reserva_id, request.user.id, codigo_introducido)
    if validacion is None:
        messages.error(request, 'El servicio de verificación (Redis) no está disponible ahora mismo.')
        return redirect('detalle_reserva', reserva_id=reserva_id)

    resultado, intentos_restantes = validacion
    if resultado == 'CADUCADO':
        messages.error(request, 'El código OTP ha caducado. Pulsa "Iniciar compra" para generar otro.')
        return redirect('detalle_reserva', reserva_id=reserva_id)
    if resultado == 'INCORRECTO':
        messages.error(request, f'Código incorrecto. Te quedan {intentos_restantes} intentos.')
        return redirect('detalle_reserva', reserva_id=reserva_id)
    if resultado == 'AGOTADO':
        redis_service.limpiar_proceso_compra(reserva_id, request.user.id)
        messages.error(request, 'Has agotado el máximo de intentos. Se ha liberado la reserva.')
        return redirect('detalle_reserva', reserva_id=reserva_id)

    # 2. Confirmamos la compra en SQL dentro de una transacción atómica con select_for_update()
    with transaction.atomic():
        reserva = get_object_or_404(
            Reserva.objects.select_for_update().select_related('vuelo', 'vendedor'),
            id=reserva_id,
        )

        motivo = _motivo_no_comprable(reserva, request.user)
        if motivo:
            redis_service.limpiar_proceso_compra(reserva_id, request.user.id)
            messages.error(request, motivo)
            return redirect('detalle_reserva', reserva_id=reserva_id)

        reserva.estado = 'VENDIDA'
        reserva.save()

        Operacion.objects.create(
            reserva=reserva,
            vendedor=reserva.vendedor,
            comprador=request.user,
            importe_pagado=reserva.precio_total_comprador,
        )

    # 3. Limpiamos Redis e informamos a MongoDB y Neo4j de la compra cerrada
    redis_service.limpiar_proceso_compra(reserva_id, request.user.id)
    redis_service.invalidar_cache_busquedas()
    mongo_service.registrar_compra(request.user, reserva.vendedor, reserva)
    neo4j_service.registrar_compra_grafo(request.user.username, reserva)

    messages.success(
        request,
        f'¡Compra completada! Has adquirido la reserva {reserva.localizador} por {reserva.precio_total_comprador} € (cesión + cambio de nombre).'
    )
    return redirect('historial_usuario')


# =========================================================================
# F2: PUBLICAR UNA NUEVA RESERVA PARA CEDER / REVENDER
# =========================================================================
@login_required(login_url='login_usuario')
def publicar_reserva(request):
    vuelos_existentes = Vuelo.objects.filter(fecha_salida__gt=timezone.now()).order_by('fecha_salida')
    fecha_defecto = (timezone.localtime() + timedelta(days=10)).strftime('%Y-%m-%dT10:30')
    contexto_form = {'vuelos': vuelos_existentes, 'fecha_defecto': fecha_defecto}

    if request.method == 'POST':
        localizador = request.POST.get('localizador', '').strip().upper()
        asiento = request.POST.get('asiento', '').strip().upper()
        vuelo_id = request.POST.get('vuelo_id', '')

        try:
            precio_cesion = Decimal(request.POST.get('precio_cesion', ''))
        except InvalidOperation:
            messages.error(request, 'El precio de cesión introducido no es válido.')
            return render(request, 'reservas/publicar.html', contexto_form)

        if not localizador or not asiento or precio_cesion <= 0:
            messages.error(request, 'Completa el localizador y asiento, e indica un precio de cesión mayor que 0 €.')
            return render(request, 'reservas/publicar.html', contexto_form)

        if Reserva.objects.filter(localizador=localizador).exists():
            messages.error(request, 'Ya existe una reserva publicada con ese código localizador.')
            return render(request, 'reservas/publicar.html', contexto_form)

        if vuelo_id and vuelo_id != 'nuevo':
            vuelo = get_object_or_404(Vuelo, id=vuelo_id)
            if vuelo.fecha_salida <= timezone.now():
                messages.error(request, 'El vuelo seleccionado ya ha salido.')
                return render(request, 'reservas/publicar.html', contexto_form)
        else:
            codigo_vuelo = request.POST.get('codigo_vuelo', '').strip().upper()
            aerolinea = request.POST.get('aerolinea', '').strip()
            origen = request.POST.get('origen', '').strip()
            destino = request.POST.get('destino', '').strip()
            fecha_str = request.POST.get('fecha_salida', '').strip()

            try:
                precio_original = Decimal(request.POST.get('precio_original', ''))
                precio_cambio = Decimal(request.POST.get('precio_cambio_nombre', ''))
                fecha_dt = timezone.make_aware(datetime.strptime(fecha_str, '%Y-%m-%dT%H:%M'))
            except (InvalidOperation, ValueError):
                messages.error(request, 'Revisa la fecha y los importes del nuevo vuelo.')
                return render(request, 'reservas/publicar.html', contexto_form)

            if not all([codigo_vuelo, aerolinea, origen, destino]) or precio_original <= 0 or precio_cambio < 0:
                messages.error(request, 'Completa todos los datos del vuelo con precios válidos.')
                return render(request, 'reservas/publicar.html', contexto_form)

            if fecha_dt <= timezone.now():
                messages.error(request, 'La fecha de salida del vuelo debe ser posterior al momento actual.')
                return render(request, 'reservas/publicar.html', contexto_form)

            vuelo = Vuelo.objects.create(
                codigo_vuelo=codigo_vuelo,
                aerolinea=aerolinea,
                origen=origen,
                destino=destino,
                fecha_salida=fecha_dt,
                precio_original=precio_original,
                precio_cambio_nombre=precio_cambio,
            )

        if Reserva.objects.filter(vuelo=vuelo, asiento=asiento, estado='DISPONIBLE').exists():
            messages.error(request, f'El asiento {asiento} ya está anunciado como disponible en ese vuelo.')
            return render(request, 'reservas/publicar.html', contexto_form)

        nueva_reserva = Reserva.objects.create(
            localizador=localizador,
            vendedor=request.user,
            vuelo=vuelo,
            asiento=asiento,
            precio_cesion=precio_cesion,
            estado='DISPONIBLE',
        )

        # Invalidamos la caché de Redis y registramos la publicación en MongoDB y Neo4j
        redis_service.invalidar_cache_busquedas()
        mongo_service.registrar_publicacion(request.user, nueva_reserva)
        neo4j_service.registrar_publicacion_grafo(request.user.username, nueva_reserva)

        messages.success(request, f'Reserva {localizador} publicada correctamente.')
        return redirect('inicio')

    return render(request, 'reservas/publicar.html', contexto_form)


# =========================================================================
# F6: HISTORIAL DEL USUARIO (COMPRAS, VENTAS Y RESERVAS EN VENTA)
# =========================================================================
@login_required(login_url='login_usuario')
def historial_usuario(request):
    mis_compras = Operacion.objects.select_related('reserva__vuelo', 'vendedor').filter(
        comprador=request.user
    ).order_by('-fecha_operacion')

    mis_ventas = Operacion.objects.select_related('reserva__vuelo', 'comprador').filter(
        vendedor=request.user
    ).order_by('-fecha_operacion')

    mis_reservas_activas = Reserva.objects.select_related('vuelo').filter(
        vendedor=request.user,
        estado='DISPONIBLE'
    ).order_by('-fecha_publicacion')

    contexto = {
        'mis_compras': mis_compras,
        'mis_ventas': mis_ventas,
        'mis_reservas_activas': mis_reservas_activas,
    }
    return render(request, 'reservas/historial.html', contexto)


# =========================================================================
# F8: PANEL DE ESTADÍSTICAS Y ACTIVIDAD (MONGODB AGGREGATE)
# =========================================================================
def estadisticas(request):
    stats = mongo_service.obtener_estadisticas()
    return render(request, 'reservas/estadisticas.html', {'stats': stats})


# =========================================================================
# F1: REGISTRO, INICIO Y CIERRE DE SESIÓN
# =========================================================================
def login_usuario(request):
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')

        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            mongo_service.registrar_login(user)
            messages.success(request, f'¡Hola de nuevo, {user.username}!')
            return redirect('inicio')
        else:
            messages.error(request, 'Usuario o contraseña incorrectos.')

    return render(request, 'reservas/login.html')


def registro_usuario(request):
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')

        if not username or not email or not password.strip():
            messages.error(request, 'Debes rellenar usuario, correo y una contraseña válida.')
        elif User.objects.filter(username=username).exists():
            messages.error(request, 'Ese nombre de usuario ya está en uso.')
        else:
            nuevo_user = User.objects.create_user(username=username, email=email, password=password)
            login(request, nuevo_user)
            mongo_service.registrar_login(nuevo_user)
            messages.success(request, f'Cuenta creada con éxito. ¡Bienvenido, {nuevo_user.username}!')
            return redirect('inicio')

    return render(request, 'reservas/registro.html')


def logout_usuario(request):
    if request.method == 'POST':
        logout(request)
        messages.info(request, 'Has cerrado sesión correctamente.')
    return redirect('inicio')
