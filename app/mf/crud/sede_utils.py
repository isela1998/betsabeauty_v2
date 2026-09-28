# NUEVO: utilidades compartidas de multisede.
#
# Ubicación sugerida: mf/crud/sede_utils.py
#
# Toda vista que lea o escriba datos por sede debe usar estas funciones en
# vez de leer request.session['sede_id'] directamente, porque aquí se
# valida SIEMPRE contra las sedes que el usuario realmente puede operar
# (la sesión podría estar desactualizada: sede desactivada, permisos
# revocados, sesión anterior a la migración a multisede, etc.).

from django.core.exceptions import PermissionDenied

from mf.crud.models import Sede


class SedeAccessError(PermissionDenied):
    """Error de acceso/selección de sede con un mensaje seguro para el usuario."""


def allowed_sede_ids(user):
    """Ids de las sedes ACTIVAS sobre las que el usuario puede operar."""
    if user.is_superuser:
        queryset = Sede.objects.filter(status=1)
    else:
        queryset = user.get_sedes_permitidas().filter(status=1)
    return list(queryset.values_list('id', flat=True))


def get_active_sede_id(request):
    """
    Devuelve el id de la sede activa, ya validado.

    - Superusuario: la de la sesión; None significa "todas las sedes".
    - Usuario normal: la de la sesión si sigue permitida; si no, la primera
      sede que tenga permitida. NUNCA devuelve None para un usuario normal
      (para él, None no puede significar "todas"); si no tiene ninguna sede
      activa, lanza SedeAccessError.
    """
    user = request.user
    allowed = allowed_sede_ids(user)
    session_id = request.session.get('sede_id')

    if user.is_superuser:
        return session_id if session_id in allowed else None

    if session_id in allowed:
        return session_id
    if allowed:
        return allowed[0]
    raise SedeAccessError('Su usuario no tiene ninguna sede activa asignada. Contacte al administrador.')


def _to_int_or_none(value):
    if value in (None, ''):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise SedeAccessError('Sede inválida.')


def resolve_write_sede_id(request, posted=None):
    """
    Sede a la que se asignará un registro NUEVO (producto, venta, etc.).

    - Superusuario: puede elegir explícitamente una sede ('posted'); si no
      envía ninguna, se usa la activa. Si tampoco hay activa ("todas las
      sedes"), debe elegir una.
    - Usuario normal: se usa SIEMPRE su sede activa. Si el formulario trae
      otra distinta, es porque la sede cambió en otra pestaña o se
      manipuló la petición: se rechaza en vez de asignarla en silencio.

    En todos los casos la sede resultante debe estar entre las permitidas.
    """
    user = request.user
    allowed = allowed_sede_ids(user)
    active = get_active_sede_id(request)
    posted = _to_int_or_none(posted)

    if user.is_superuser:
        target = posted if posted is not None else active
        if target is None:
            raise SedeAccessError('Debe seleccionar una sede.')
    else:
        if posted is not None and posted != active:
            raise SedeAccessError(
                'La sede activa cambió mientras trabajaba. Recargue la página e intente de nuevo.'
            )
        target = active

    if target not in allowed:
        raise SedeAccessError('No tiene acceso a la sede seleccionada.')
    return target


def _next_counter(sede_id, field_name):
    """
    Genera el siguiente número de un documento (factura, presupuesto...) de
    forma atómica e independiente por sede: cada sede lleva su propia
    numeración porque administra sus cuentas por separado.

    select_for_update() bloquea la fila de esa Sede como mutex: si dos
    ventas de la MISMA sede se guardan al mismo tiempo, la segunda espera a
    que la primera termine su transacción antes de leer el contador, así
    nunca se repite un número. Ventas de sedes distintas no se bloquean
    entre sí (cada una bloquea una fila distinta de Sede).

    Debe llamarse dentro del transaction.atomic() que guarda el documento
    completo (Sale/Budget + sus detalles), para que el bloqueo se libere
    junto con el commit o el rollback de toda la operación.
    """
    sede = Sede.objects.select_for_update().get(pk=sede_id)
    number = getattr(sede, field_name)
    setattr(sede, field_name, number + 1)
    sede.save(update_fields=[field_name])
    return f'{number:0>8}'


def next_invoice_number(sede_id):
    return _next_counter(sede_id, 'next_invoice_number')


def next_budget_number(sede_id):
    return _next_counter(sede_id, 'next_budget_number')
